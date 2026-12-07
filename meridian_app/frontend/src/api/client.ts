/** Typed REST client: one function per backend route, types from schema.d.ts (npm run gen:api). */
import type { components, operations } from "./schema";

/**
 * Responses always carry every field (pydantic dumps defaults), but OpenAPI lists defaulted
 * fields as optional. `Filled` drops that optionality (nullability stays) for response types.
 */
export type Filled<T> = T extends (infer U)[] ? Filled<U>[]
  : T extends object ? { [P in keyof T]-?: Filled<Exclude<T[P], undefined>> } : T;

/** Raw schemas: use for request bodies built by hand (e.g. ConfigChanges). */
export type Raw = components["schemas"];
/** Schemas as the server returns them. */
export type S = { [K in keyof Raw]: Filled<Raw[K]> };

type JsonBody<Op> = Op extends { requestBody?: { content: { "application/json": infer B } } } ? B : never;
type Resp<Op> = Op extends { responses: { 200: { content: { "application/json": infer R } } } } ? Filled<R> : never;
type In<K extends keyof operations> = JsonBody<operations[K]>;
type Out<K extends keyof operations> = Resp<operations[K]>;

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

function detail(res: Response, body: unknown, text: string): string {
  const d = (body as { detail?: unknown } | null)?.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d)) // FastAPI 422: [{loc, msg}]
    return d.map((e: { loc?: unknown[]; msg?: string }) => `${(e.loc ?? []).slice(1).join(".")}: ${e.msg}`).join("; ");
  // Not our JSON (a proxy page, a plain-text 500): status text plus a short excerpt.
  const excerpt = body === undefined ? text.trim().slice(0, 200) : "";
  return [`HTTP ${res.status}${res.statusText ? ` ${res.statusText}` : ""}`, excerpt].filter(Boolean).join(": ");
}

async function request<T>(method: string, url: string, body?: unknown, form?: FormData): Promise<T> {
  const init: RequestInit = { method };
  if (form) init.body = form;
  else if (body !== undefined) {
    init.body = JSON.stringify(body);
    init.headers = { "Content-Type": "application/json" };
  }
  const res = await fetch(url, init);
  const text = await res.text();
  let data: unknown = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = undefined; // not JSON
    }
  }
  if (!res.ok) throw new ApiError(res.status, detail(res, data, text));
  if (data === undefined) throw new ApiError(res.status, `unexpected non-JSON response from ${url}`);
  return data as T;
}

const enc = encodeURIComponent;
const glob = <K extends keyof operations>(name: K) =>
  (body?: In<K>) => request<Out<K>>("POST", `/api/actions/${name}`, body);
const proj = <K extends keyof operations>(name: K) =>
  (pid: string, body?: In<K>) => request<Out<K>>("POST", `/api/projects/${enc(pid)}/actions/${name}`, body);
const projReq = <K extends keyof operations>(name: K) =>
  (pid: string, body: In<K>) => request<Out<K>>("POST", `/api/projects/${enc(pid)}/actions/${name}`, body);

export const api = {
  health: () => request<Out<"health">>("GET", "/api/health"),
  getMeta: glob("get_meta"),
  // projects
  listProjects: glob("list_projects"),
  createProject: (body: In<"create_project">) => glob("create_project")(body),
  getProjectState: proj("get_project_state"),
  // data
  listFiles: proj("list_files"),
  uploadFiles: (pid: string, files: File[]) => {
    const form = new FormData();
    for (const f of files) form.append("files", f, f.name);
    return request<Out<"upload_files">>("POST", `/api/projects/${enc(pid)}/files`, undefined, form);
  },
  listRecipes: proj("list_recipes"),
  runRecipe: projReq("run_recipe"),
  listPackages: proj("list_packages"),
  getPackage: projReq("get_package"),
  // configs
  createConfig: projReq("create_config"),
  getConfig: projReq("get_config"),
  listConfigs: proj("list_configs"),
  updateConfig: projReq("update_config"),
  setPriors: projReq("set_priors"),
  validateConfig: projReq("validate_config"),
  runStage0: projReq("run_stage0"),
  // runs
  submitFit: projReq("submit_fit"),
  listRuns: proj("list_runs"),
  getRun: projReq("get_run"),
  getRunTimeseries: projReq("get_run_timeseries"),
  getRunWeeks: projReq("get_run_weeks"),
  getWindowSpend: projReq("get_window_spend"),
  compareRuns: projReq("compare_runs"),
  // planning (S2): response curves + budget optimization scenarios
  getRunCurves: projReq("get_run_curves"),
  getCurveSummary: projReq("get_curve_summary"),
  runOptimization: projReq("run_optimization"),
  listOptimizations: proj("list_optimizations"),
  getOptimization: projReq("get_optimization"),
  compareOptimizations: projReq("compare_optimizations"),
  // business knowledge (S3): company defaults (global), brief, expectations, taxonomy, checks
  getCompanyDefaults: glob("get_company_defaults"),
  saveCompanyDefaults: (body: In<"save_company_defaults">) => glob("save_company_defaults")(body),
  getBrief: proj("get_brief"),
  saveBrief: projReq("save_brief"),
  approveBrief: proj("approve_brief"),
  listExpectations: proj("list_expectations"),
  addExpectations: projReq("add_expectations"),
  updateExpectation: projReq("update_expectation"),
  removeExpectations: projReq("remove_expectations"),
  restoreCompanyDefaults: proj("restore_company_defaults"),
  getTaxonomy: proj("get_taxonomy"),
  setChannelTypes: projReq("set_channel_types"),
  checkExpectations: projReq("check_expectations"),
  // prior proposals + approvals (S3)
  proposePriors: projReq("propose_priors"),
  listPriorProposals: proj("list_prior_proposals"),
  getPriorProposal: projReq("get_prior_proposal"),
  approvePriorProposal: projReq("approve_prior_proposal"),
  rejectPriorProposal: projReq("reject_prior_proposal"),
  approveConfigPriors: projReq("approve_config_priors"),
  // data import + review (S4): file inspection, import specs, package status, comparison
  inspectFile: projReq("inspect_file"),
  suggestImport: projReq("suggest_import"),
  getImportSpec: projReq("get_import_spec"),
  listImportSpecs: proj("list_import_specs"),
  editImportSpec: projReq("edit_import_spec"),
  saveImportSpec: projReq("save_import_spec"),
  applySpecToFile: projReq("apply_spec_to_file"),
  previewImport: projReq("preview_import"),
  buildPackage: projReq("build_package"),
  approvePackage: projReq("approve_package"),
  rejectPackage: projReq("reject_package"),
  comparePackages: projReq("compare_packages"),
  editPackageDictionary: projReq("edit_package_dictionary"),
  // derived variables (S7): holiday names and dates for a country (default range: the newest package's weeks)
  listHolidays: proj("list_holidays"),
  listHolidayCountries: glob("list_holiday_countries"),
  // public data (S7): allowlisted sources; the plan sends nothing, the fetch is a job
  listPublicSources: proj("list_public_sources"),
  listPublicSourceCatalog: glob("list_public_source_catalog"),
  getPublicFetchPlan: projReq("get_public_fetch_plan"),
  fetchPublicSeries: projReq("fetch_public_series"),
  // data-prep agent (S4)
  startDataPrep: projReq("start_data_prep"),
  continueDataPrep: projReq("continue_data_prep"),
  getDataPrep: projReq("get_data_prep"),
  // experiment engine (S5)
  startExperiment: projReq("start_experiment"),
  listExperiments: proj("list_experiments"),
  getExperiment: projReq("get_experiment"),
  addScenarios: projReq("add_scenarios"),
  confirmScenarios: projReq("confirm_scenarios"),
  cancelScenario: projReq("cancel_scenario"),
  stopExperiment: projReq("stop_experiment"),
  continueExperiment: projReq("continue_experiment"),
  promoteRun: projReq("promote_run"),
  suggestKnots: projReq("suggest_knots"),
  getExperimentLog: projReq("get_experiment_log"),
  // run export + reference models (S6)
  exportRun: projReq("export_run"),
  listReferences: proj("list_references"),
  getReference: projReq("get_reference"),
  importReference: projReq("import_reference"),
  saveReference: projReq("save_reference"),
  deleteReference: projReq("delete_reference"),
  referenceTemplate: glob("reference_template"),
  compareReference: projReq("compare_reference"),
  // jobs
  listJobs: proj("list_jobs"),
  getJob: projReq("get_job"),
  cancelJob: projReq("cancel_job"),
  // timeline + chat
  timeline: (pid: string, afterId?: number) =>
    request<Out<"get_timeline">>("GET", `/api/projects/${enc(pid)}/timeline${afterId != null ? `?after_id=${afterId}` : ""}`),
  chatSend: (pid: string, body: In<"chat_send">) =>
    request<Out<"chat_send">>("POST", `/api/projects/${enc(pid)}/chat`, body),
  chatStop: (pid: string) => request<Out<"chat_stop">>("POST", `/api/projects/${enc(pid)}/chat/stop`),
  chatConfirm: (pid: string, functionCallId: string, body: In<"chat_confirm">) =>
    request<Out<"chat_confirm">>("POST", `/api/projects/${enc(pid)}/chat/confirmations/${enc(functionCallId)}`, body),
  chatHistory: (pid: string) => request<Out<"chat_history">>("GET", `/api/projects/${enc(pid)}/chat/history`),
  chatStatus: (pid: string) => request<Out<"chat_status">>("GET", `/api/projects/${enc(pid)}/chat/status`),
};

export const eventsUrl = (pid: string) => `/api/projects/${enc(pid)}/events`;
