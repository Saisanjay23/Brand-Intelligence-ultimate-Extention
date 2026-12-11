// Shared by the options page and the service worker, including for settings
// saved before address validation was added. Never include user input in errors.
function normalizeBackendAddress(raw) {
  const error = "Use ws:// or wss:// with localhost or 127.0.0.1. Remove any username, password, or fragment.";
  if (raw != null && typeof raw !== "string") throw new Error(error);
  const input = (raw || "").trim();
  if (!input) return "ws://127.0.0.1:8001/extension/ws";

  // Reject ambiguous spellings and even empty credentials or fragments, which
  // URL.username and URL.hash alone cannot distinguish from missing ones.
  const authority = /^wss?:\/\/([^/?#]+)/i.exec(input);
  if (!authority || authority[1].includes("@") || /[#\\\x00-\x1f\x7f]/.test(input)) {
    throw new Error(error);
  }
  let url;
  try { url = new URL(input); } catch { throw new Error(error); }
  // These exact hosts also appear in the extension's connect-src policy.
  if (url.hostname !== "localhost" && url.hostname !== "127.0.0.1") {
    throw new Error(error);
  }
  return url.href;
}
