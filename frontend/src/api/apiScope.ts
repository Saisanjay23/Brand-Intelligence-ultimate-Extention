// WHICH BACKEND MOUNT A SHARED SCREEN TALKS TO.
//
// The discovery grid and the analysis workspace are used in two places: on
// a client's Live Results page, and inside a Quick search (pages/
// QuickView.tsx). They are the same screens with the same features; the
// only difference is which API they call -- `/discovery/...` for a client,
// `/quick/discovery/...` for a quick search, whose results are stored apart
// from every client's (backend/api/quick.py).
//
// So instead of importing `discoveryApi`/`analysisApi` directly, those
// screens read them from these contexts. With no provider above them --
// every client page -- they get exactly the objects they always imported.
// QuickView wraps them in providers carrying the /quick instances.
import { createContext, useContext } from "react";
import { analysisApi, type AnalysisApi } from "./analysisApi";
import { discoveryApi, type DiscoveryApi } from "./discoveryApi";

export const DiscoveryApiContext = createContext<DiscoveryApi>(discoveryApi);
export const AnalysisApiContext = createContext<AnalysisApi>(analysisApi);

export function useDiscoveryApi(): DiscoveryApi {
  return useContext(DiscoveryApiContext);
}

export function useAnalysisApi(): AnalysisApi {
  return useContext(AnalysisApiContext);
}
