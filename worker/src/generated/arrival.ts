// arrival.json's type, written with it.
export interface InboundArrival {
  provider: "cloudflare_api" | "github_app" | "host" | "pocket_id" | "tailscale";
  event: string;
  subject?: string;
  delivery_id: string;
  received_at: string;
  about?: string;
  said_at?: string;
  fact?: Record<string, string>;
  token?: string;
}
