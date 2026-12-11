// Chrome serializes this function into the active document's isolated world.
// Keep its dependencies inside the function.
function runAssistantPageAction(command, query = "", expectedUrl) {
  const fail = message => ({ ok: false, message });
  if (expectedUrl !== undefined && expectedUrl !== location.href) {
    return fail("The page changed. Run the command again on the current page.");
  }
  if (!document.body) return fail("The page is still loading. Try again shortly.");

  const focused = document.activeElement;
  const credentialField = focused?.matches('input[type="password" i],input[autocomplete~="one-time-code" i]');
  const verificationFrame = focused?.tagName === "IFRAME" &&
    /\b(?:captcha|recaptcha|hcaptcha|human verification|security challenge)\b/i.test(
      focused.title + " " + (focused.getAttribute("aria-label") || ""));
  if ((credentialField || verificationFrame) && focused.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) {
    const rect = focused.getBoundingClientRect();
    const left = Math.max(0, rect.left), right = Math.min(innerWidth, rect.right);
    const top = Math.max(0, rect.top), bottom = Math.min(innerHeight, rect.bottom);
    if (left < right && top < bottom && document.elementFromPoint((left + right) / 2, (top + bottom) / 2) === focused) {
      return fail("Finish the sign-in or verification step in the tab, then try the command again.");
    }
  }

  const scrollBehavior = () =>
    matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth";
  const root = document.scrollingElement || document.documentElement;
  const canScroll = element => {
    if (element === root) return element.scrollHeight > element.clientHeight + 1;
    return element.clientHeight > 0 && element.scrollHeight > element.clientHeight + 1
      && /^(auto|scroll|overlay)$/.test(getComputedStyle(element).overflowY);
  };
  const scrollers = function* (element) {
    for (; element && element !== root; element = element.parentElement) {
      if (canScroll(element)) yield element;
    }
    if (canScroll(root)) yield root;
  };

  if (command === "scrollDown" || command === "scrollUp") {
    const direction = command === "scrollDown" ? 1 : -1;
    const center = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
    for (const element of scrollers(center)) {
      const remaining = direction > 0
        ? element.scrollHeight - element.clientHeight - element.scrollTop : element.scrollTop;
      if (remaining < 1) continue;
      // A little overlap keeps the previous line in view.
      const distance = Math.min(remaining, Math.max(1, Math.round(element.clientHeight * 0.9)));
      element.scrollBy({ top: direction * distance, behavior: scrollBehavior() });
      return { ok: true, message: direction > 0 ? "Scrolled down." : "Scrolled up." };
    }
    return { ok: true, message: direction > 0 ? "Already at the bottom." : "Already at the top." };
  }

  if (!["outline", "links", "read", "find"].includes(command)) return fail("Unknown page command.");
  if (command === "find" && (typeof query !== "string" || !query.trim() || query.trim().length > 240)) {
    return fail("Enter between 1 and 240 characters to find.");
  }

  const excluded = "script,style,noscript,template,iframe,object,embed,canvas,svg,form,input,textarea,select,button,[contenteditable],[role=textbox],[role=searchbox],[role=combobox],[role=spinbutton],[data-private],[hidden],[inert],[aria-hidden=true i]";
  const headings = "h1,h2,h3,h4,h5,h6,[role=heading]";
  const blocks = headings + ",p,li,dt,dd,td,th,blockquote,pre,figcaption,div,section,article,main,body";
  const eligible = element => {
    if (element.matches(excluded) || element.isContentEditable) return false;
    const style = getComputedStyle(element);
    return style.display !== "none" && style.visibility === "visible"
      && style.opacity !== "0" && style.contentVisibility !== "hidden"
      && style.clip !== "rect(0px, 0px, 0px, 0px)" && style.clipPath !== "inset(50%)";
  };
  let scope = document.body;
  if (command === "read") {
    // Prefer the main landmark even if a sidebar article appears first. Check
    // ancestors as well before starting the traversal partway down the tree.
    for (const selector of ["main,[role=main]", "article"]) {
      const candidate = Array.from(document.querySelectorAll(selector)).slice(0, 32).find(element => {
        if (!element.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
        for (let parent = element; parent; parent = parent.parentElement) {
          if (!eligible(parent)) return false;
        }
        return true;
      });
      if (candidate) {
        scope = candidate;
        break;
      }
    }
  }
  const selector = command === "outline" ? headings : command === "links" ? "a[href]" : blocks;
  const pattern = command === "find" ? new RegExp(query.trim()
    .replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/\s+/g, "\\s+"), "iu") : null;
  const items = [];
  const resultLimit = command === "read" ? 60 : 30;
  const charLimit = command === "read" ? 5500 : 160;
  let returnedChars = 0;
  let visited = 0;
  let inspectedChars = 0;
  let group = null;
  let buffer = "";
  let segments = [];

  function revealMatch() {
    const match = pattern.exec(buffer);
    if (!match) return false;
    const last = match.index + match[0].length - 1;
    const start = segments.find(part => part.end > match.index);
    const end = segments.find(part => part.end > last);
    if (!start || !end) return false;
    const range = document.createRange();
    range.setStart(start.node, match.index - start.start);
    range.setEnd(end.node, last - end.start + 1);
    const rect = range.getClientRects()[0];
    if (!rect || !rect.width || !rect.height) return false;
    let y = rect.top;
    for (const element of scrollers(start.node.parentElement)) {
      const top = element === root ? 0 : element.getBoundingClientRect().top + element.clientTop;
      const height = element.clientHeight;
      if (y >= top && y + rect.height <= top + height) continue;
      const offset = Math.max(0, Math.min(element.scrollHeight - height,
        element.scrollTop + y - top - (height - rect.height) / 2));
      y -= offset - element.scrollTop;
      element.scrollTo({ top: offset, behavior: scrollBehavior() });
    }
    const selection = getSelection();
    if (selection) {
      selection.removeAllRanges();
      selection.addRange(range);
    }
    return true;
  }

  function finishGroup() {
    if (!group) return false;
    if (pattern) return revealMatch();
    let label = buffer.replace(/\s+/g, " ").trim();
    if (!label && command === "links") label = group.getAttribute("aria-label") || group.title || "";
    label = label.replace(/\s+/g, " ").trim().slice(0, command === "read" ? charLimit - returnedChars : charLimit);
    if (!label) return false;
    if (command === "outline") {
      const level = /^[1-6]$/.test(group.tagName.slice(1)) ? group.tagName.slice(1) : group.getAttribute("aria-level");
      if (/^[1-6]$/.test(level)) label = "H" + level + " · " + label;
    }
    items.push(label);
    returnedChars += label.length;
    return false;
  }

  // Walk rendered light-DOM text in document order. Skip whole private/hidden
  // subtrees and bound work even on extremely large or deeply nested pages.
  let node = eligible(document.documentElement) ? scope : null;
  while (node && visited < 24000 && inspectedChars < 500000 && items.length < resultLimit
         && (command !== "read" || returnedChars < charLimit)) {
    visited++;
    let descend = true;
    let owner = null;
    let value = "";
    if (node.parentElement?.matches("details:not([open])") &&
        (node.nodeType !== Node.ELEMENT_NODE || !node.matches("summary:first-of-type"))) {
      descend = false;
    } else if (node.nodeType === Node.ELEMENT_NODE) {
      descend = eligible(node);
      if (descend && command === "links" && node.matches(selector) && node.getClientRects().length) owner = node;
      if (descend && node.tagName === "IMG" && command === "links") {
        owner = node.closest(selector);
        value = (node.alt || "").slice(0, charLimit);
      }
      if (descend && node.tagName === "BR" && !pattern) {
        owner = node.closest(selector);
        value = " ";
      }
    } else if (node.nodeType === Node.TEXT_NODE) {
      owner = node.parentElement.closest(selector);
      if (owner) {
        value = node.substringData(0, Math.min(node.length, 500000 - inspectedChars));
        inspectedChars += value.length;
      }
    }
    if ((owner && owner !== group) || (pattern && (!descend || node.nodeName === "BR"))) {
      if (finishGroup()) return { ok: true, message: "Found and selected the text." };
      group = owner;
      buffer = "";
      segments = [];
    }
    if (owner && value) {
      if (pattern) segments.push({ node, start: buffer.length, end: buffer.length + value.length });
      buffer += pattern ? value : value.slice(0, Math.max(0, charLimit + 1 - buffer.length));
    }
    if (descend && node.firstChild) {
      node = node.firstChild;
      continue;
    }
    while (node && node !== scope && !node.nextSibling) node = node.parentNode;
    node = node && node !== scope ? node.nextSibling : null;
  }
  const limited = !!node || inspectedChars >= 500000;
  if (items.length < resultLimit && (command !== "read" || returnedChars < charLimit) && finishGroup()) {
    return { ok: true, message: "Found and selected the text." };
  }
  if (pattern) return fail(limited ? "No match in the portion searched." : "No matching visible text found.");
  const noun = command === "read" ? "passage" : command === "outline" ? "heading" : "link";
  if (!items.length) return { ok: true, message: "No readable " + noun + "s found" + (limited ? " in the portion checked." : "."), items };
  return { ok: true, message: (limited ? "Showing the first " : "Showing ") + items.length + " " + noun + (items.length === 1 ? "." : "s."), items };
}
