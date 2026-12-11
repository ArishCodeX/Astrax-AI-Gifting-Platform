// Shapes mirror the backend's response models (edge_si/api/requests.py, server.py). Do not add fields here
// that the API does not return.

export type Role = 'buyer' | 'admin';

export interface LoginOut { access_token: string; token_type: string; expires_in: number; role: Role }
export interface MeOut { username: string; role: Role }
export interface UserOut { username: string; role: Role; company: string; created_at: number; disabled: boolean }

export type Preference = 'eco_friendly' | 'plastic_free' | 'locally_made' | 'handmade';
export type RequestStatus = 'curating' | 'ready' | 'with_team' | 'team_replied' | 'approved' | 'cancelled';
export type ProposalSource = 'ai' | 'team' | 'client';

export interface ProposalItem {
  product_id: string;
  name: string | null;
  category: string | null;
  tags: string[];
  unit_price: number;
  qty_per_hamper: number;
  weight_g: number;
  carbon_saved_g: number;
  plastic_saved_g: number;
  image_url: string | null;
}

export interface Proposal {
  id: string;
  request_id: string;
  source: ProposalSource;
  items: ProposalItem[];
  per_gift: number;
  quantity: number;
  order_total: number;
  budget_used_pct: number;
  co2_saved_g: number;
  plastic_saved_g: number;
  ledger_request_id: string | null;
  created_at: string;
}

export interface RequestMessage {
  id: number;
  role: 'client' | 'ai' | 'team' | 'system' | string;
  author: string;
  content: string;
  proposal_id: string | null;
  created_at: string;
}

export interface GiftRequest {
  id: string;
  company: string;
  created_by: string;
  occasion: string;
  recipients_count: number;
  budget_per_gift: number;
  preferences: string[];
  notes: string;
  status: RequestStatus;
  session_id: string | null;
  human_si_ticket_id: string | null;
  current_proposal: Proposal | null;
  created_at: string;
  updated_at: string;
}

export interface GiftRequestDetail extends GiftRequest { messages: RequestMessage[] }
export interface RequestList { items: GiftRequest[]; total: number; limit: number; offset: number }

export interface GiftBrief {
  occasion: string;
  recipients_count: number;
  budget_per_gift: number;
  preferences: Preference[];
  notes: string;
}

export interface Receipt {
  ledger_request_id: string;
  block_index: number;
  block_hash: string;
  prev_hash: string;
  signed: boolean;
  approved_at: string;
}
export interface ApproveOut { request_id: string; proposal_id: string; status: string; receipt: Receipt }

export interface Product {
  id: string;
  name: string;
  category: string;
  price: number;
  weight_g: number;
  carbon_saved_g: number;
  plastic_saved_g: number;
  value_score: number;
  tags: string[];
  stock: number;
  image_url: string | null;
  description: string;
  maker: string;
}
