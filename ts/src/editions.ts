// The Developer Edition and Enterprise capability table, as data.
//
// editions.json is generated from docs/editions.yaml by scripts/gen_editions.py
// (do not edit it by hand) and ships in the package as dist/editions.json. The
// Python package carries the same file as watchlight/_editions.json.
import data from "./editions.json";

/** Where an edition stands on one capability. */
export type EditionStatus = "included" | "in_process" | "not_included";

/** The readiness report row a capability answers, if any. */
export type EditionsReportRow =
  | "governed_tools"
  | "authorization_tests"
  | "delegation_restrictions"
  | "approval_requirements"
  | "independent_enforcement"
  | "runtime_containment"
  | "fleet_wide_revocation"
  | "signed_execution_evidence"
  | "production_readiness";

export interface EditionsCapability {
  id: string;
  capability: string;
  description: string;
  /** `basis` lists `path::symbol` pointers into the Developer Edition repository. */
  de: { status: EditionStatus; note?: string; basis?: string[] };
  /** `basis` names the Enterprise components that provide the capability. */
  enterprise: { status: EditionStatus; basis?: string[] };
  report_row: EditionsReportRow | null;
}

export interface EditionsTable {
  schema: "watchlight.editions/v1";
  editions: { de: string; enterprise: string };
  capabilities: EditionsCapability[];
}

/** The capability table, in render order. */
export const editions: EditionsTable = data as EditionsTable;
