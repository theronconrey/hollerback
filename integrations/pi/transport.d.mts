// Type declarations for transport.mjs, so extension.ts passes a strict compile.
export interface HollerbackDM { id: string; text: string }
export interface HollerbackConfig {
  baseUrl: string;
  token: string;
  ownerAci: string;
  reconnectMs?: number;
  sendTimeoutMs?: number;
  whoamiTimeoutMs?: number;
}
export interface HollerbackTransport {
  follow(options: {
    signal: AbortSignal;
    onMessage(message: HollerbackDM): void;
    onStatus(status: string): void;
  }): void | Promise<void>;
  whoami(options?: { signal?: AbortSignal }): Promise<"answerer" | "not answerer" | "other owner" | "not heard" | "failed">;
  send(text: string, options?: { signal?: AbortSignal }): Promise<{
    status: "sent" | "refused" | "rejected" | "unknown";
    error?: string;
  }>;
}
export function createTransport(config: HollerbackConfig & { fetchImpl?: typeof fetch }): HollerbackTransport;
export function isOwnerAci(value: unknown): value is string;
