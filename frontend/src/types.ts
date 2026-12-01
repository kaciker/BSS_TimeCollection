export type IdentificationMode = "RFID" | "KEYPAD" | "BOTH";
export type IdentificationMethod = "RFID" | "KEYPAD";

export interface TerminalAction {
  code: string;
  label: string;
  has_subactions: boolean;
  visual_key?: string | null;
}

export interface TerminalConfig {
  terminal_role?: string;
  code: string;
  name: string;
  identification_mode: IdentificationMode;
  exit_menu_timeout_seconds: number;
  actions: TerminalAction[];
}

export interface TerminalPairingStart {
  pairing_code: string;
  request_token: string;
  expires_at: string;
  poll_after_seconds: number;
}

export interface TerminalPairingStatus {
  status: "WAITING" | "APPROVED";
  config?: TerminalConfig | null;
}

export interface CapturedEvent {
  id: string;
  action_code: string;
  action_label: string;
  event_datetime: string;
  delivery_status: string;
}

export interface ScanResponse {
  flow: "ENTRY_RECORDED" | "EXIT_REQUIRED" | "SUBACTION_REQUIRED" | "EXIT_RECORDED" | "DUPLICATE_IGNORED" | "FACTORY_ENTRY_RECORDED" | "FACTORY_EXIT_RECORDED" | "ALREADY_INSIDE" | "ALREADY_OUTSIDE";
  worker_state: "INSIDE" | "OUTSIDE";
  event?: CapturedEvent;
  actions: TerminalAction[];
}

export interface AdminTerminal {
  factory_code: string;
  terminal_role?: string;
  code: string;
  name: string;
  external_device_id: string;
  identification_mode: IdentificationMode;
  exit_menu_timeout_seconds: number;
  reporter_id_type: string;
  oracle_attributes: Record<string, unknown>;
  active: boolean;
  action_codes: string[];
  provisioned: boolean;
  activation_pending: boolean;
  exit_policy_mode: "DISABLED" | "SAME_TERMINAL" | "SAME_WORK_CELL" | "INHERIT";
  effective_exit_policy_mode: "DISABLED" | "SAME_TERMINAL" | "SAME_WORK_CELL";
  global_exit_policy_mode: "DISABLED" | "SAME_TERMINAL" | "SAME_WORK_CELL";
  activation_token?: string | null;
  project_line_id?: number | null; workshop_id?: number | null; subworkshop_id?: number | null; structure_path?: string | null;
  oracle_work_area_code?: string | null; oracle_machine_code?: string | null; oracle_cell_code?: string | null; oracle_structure_ready?: boolean;
}

export interface Factory { id: number; code: string; name: string; location?: string | null; country?: string | null; timezone: string; active: boolean; created_at: string; updated_at: string }
export interface InstallationSettings { default_factory_code: string | null; default_factory: Factory | null; configuration_error: string | null }

export interface TerminalProvisioning {
  code: string;
  activation_token: string;
}

export interface AdminAction {
  code: string;
  label: string;
  supplier_device_event: string;
  oracle_supplier_event: string;
  state_effect: "ENTER" | "EXIT";
  oracle_payroll_time_type?: string | null;
  oracle_ready?: boolean;
  oracle_mapping_error?: string | null;
  oracle_attributes: Record<string, unknown>;
  oracle_activity_mode?: "TRANSITION" | "END" | null;
  display_order: number;
  requires_subaction: boolean;
  parent_action_code?: string | null;
  subaction_codes: string[];
  visual_key?: string | null;
  show_on_terminal: boolean;
  active: boolean;
}

export interface AdminEvent {
  id: string;
  terminal_code: string;
  action_label: string;
  reporter_id: string;
  event_datetime: string;
  delivery_status: string;
  attempt_count: number;
}

export interface StructureItem { id: number; code: string; description: string; active: boolean; workshop_id?: number; subworkshop_id?: number; oracle_work_area_code?: string | null; oracle_machine_code?: string | null; oracle_cell_code?: string | null }
export interface StructureData { workshops: StructureItem[]; subworkshops: StructureItem[]; project_lines: StructureItem[] }
export interface OracleCatalogue { payroll_time_types: (string | {code:string;description?:string|null;active?:boolean})[]; work_areas: {code:string;description:string;active?:boolean}[]; machines: {code:string;description:string;work_area:string;active?:boolean}[]; cells: {code:string;description:string;machine:string;active?:boolean}[] }
