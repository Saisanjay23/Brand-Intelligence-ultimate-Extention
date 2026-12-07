// Quick Analysis's own workspace: the same store the client Analysis page
// uses (services/analysisSession.ts), as a SEPARATE instance pointed at the
// /quick API. Module-level for the same reason the client one is -- it has
// to outlive the page being unmounted on a tab switch -- and separate so a
// quick search's analysis can never appear in, poll for, or be deleted from
// a client's workspace (or the other way round).
import { quickAnalysisApi } from "../api/quickApi";
import { createAnalysisSession } from "./analysisSession";

export const quickAnalysisSession = createAnalysisSession(quickAnalysisApi);
