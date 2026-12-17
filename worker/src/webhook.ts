// A provider's webhook, verified and read into the events it carries
// (index.ts states the security properties).
import routes from "./generated/routes.json";
import type { InboundArrival } from "./generated/arrival";
import { arrivalBound, FACT_TEXT, withinContract } from "./hub";
import { verify } from "./verify";

// Each route's provider is one the contract takes: both are derived from INBOUND.
export type Route = (typeof routes.providers)[number] & Pick<InboundArrival, "provider">;

/** What an event whose names are outside the contract is sent as. */
export const UNKNOWN = "unknown";

/** The value at an RFC 6901 pointer, or undefined where the path ends. */
function pointer(document: unknown, path: string): unknown {
  return path
    .split("/")
    .slice(1)
    .map((token) => token.replaceAll("~1", "/").replaceAll("~0", "~"))
    .reduce<unknown>(
      (node, token) => (node !== null && typeof node === "object" ? (node as Record<string, unknown>)[token] : undefined),
      document,
    );
}

const text = (value: unknown): string => (typeof value === "string" ? value : "");

/** A string, or a whole number or a true or false as its JSON text, as a body states a scalar; else "". */
const scalar = (value: unknown): string =>
  typeof value === "boolean" || Number.isInteger(value) ? String(value) : text(value);

/** An author's free text as a fact carries it: its first line, cut to the contract's bound. */
const line = (value: string): string =>
  [...(value.split("\n", 1)[0] ?? "").replace(/\r$/, "")].slice(0, FACT_TEXT).join("");

/**
 * What the body says of the event named `name`, the action after its dot, by
 * the fact its route declares for that event or its name: the scalar at each
 * pointer as text, a free text's (`{at}`) as its line, a value the body leaves
 * empty left out. Nothing for an event with no fact. As `EventFact.read` in
 * inbound_spec.py reads it.
 */
function told(route: Route, name: string, item: unknown): Pick<InboundArrival, "about" | "said_at" | "fact"> {
  const facts = new Map(Object.entries(route.facts));
  const fact = facts.get(name) ?? facts.get(name.split(".")[0] ?? "");
  if (!fact) return {};
  const at = (path: string) => scalar(pointer(item, path));
  const value = (path: string | { at: string }) => (typeof path === "string" ? at(path) : line(at(path.at)));
  return {
    about: at(fact.about),
    said_at: fact.said_at.map(at).find(Boolean) ?? "",
    fact: Object.fromEntries(
      Object.entries(fact.values).flatMap(([field, path]) => (value(path) ? [[field, value(path)]] : [])),
    ),
  };
}

export const answer = (status: number): Response => new Response(null, { status });

/** The one Hub every listener and every event meets at. */
export const hub = (env: Env) => env.HUB.getByName("hub");

export async function webhook(request: Request, env: Env, route: Route): Promise<Response> {
  if (request.method !== "POST") return answer(405);
  // Bounded before the body is read: a provider states its length, and
  // sends nothing larger than its declared cap.
  const length = request.headers.get("Content-Length") ?? "";
  if (!/^\d+$/.test(length)) return answer(411);
  if (Number(length) > route.max_body_bytes) return answer(413);
  const body = new Uint8Array(await request.arrayBuffer());
  const secret = (env as unknown as Record<string, unknown>)[route.secret_binding];
  if (!(await verify(route.scheme, text(secret), request.headers.get(route.scheme.header), body))) return answer(401);

  let payload: unknown;
  try {
    payload = JSON.parse(new TextDecoder().decode(body));
  } catch {
    return answer(400);
  }
  const sent: unknown = route.batch_pointer === null ? [payload] : pointer(payload, route.batch_pointer);
  if (!Array.isArray(sent)) return answer(400);
  const header = (name: string) => (name ? request.headers.get(name) : null);
  const named = header(route.event_header);
  // A provider that names no delivery has it named by the body it signed, so
  // the same body sent again is the event already stored.
  const delivery = route.delivery_header
    ? (header(route.delivery_header) ?? "")
    : new Uint8Array(await crypto.subtle.digest("SHA-256", body)).toHex();
  const received_at = new Date().toISOString();
  // Every event a verified request carries is sent, one HQ takes or not, so
  // a provider's test event or a new event type shows in HQ.
  const events = sent.map((item: unknown, index): InboundArrival => {
    const name = named ?? (text(pointer(item, route.event_pointer)) || route.unnamed_event);
    const action = route.action_pointer ? text(pointer(item, route.action_pointer)) : "";
    const event = action ? `${name}.${action}` : name;
    const placed = route.batch_pointer === null ? delivery : `${delivery}.${index}`;
    const arrival: InboundArrival = {
      provider: route.provider,
      event,
      subject: route.subject_pointer ? text(pointer(item, route.subject_pointer)) : "",
      // An event that names itself keeps its name in whichever body carries
      // it, so a batch sent again in a new envelope is the events stored.
      delivery_id: (route.delivery_pointer && text(pointer(item, route.delivery_pointer))) || placed,
      received_at,
      ...told(route, event, item),
    };
    // A verified event outside the contract is sent all the same: without its
    // fact, so HQ asks the readings it makes due, else by its names alone, as
    // one HQ does not take. A refusal reaches HQ only as a delivery its sender
    // logs as failed, and a sender that resends holds every later event behind it.
    const { about: _about, said_at: _said, fact: _fact, ...names } = arrival;
    const unknown = { provider: route.provider, event: UNKNOWN, delivery_id: arrival.delivery_id, received_at };
    return [arrival, names, unknown, { ...unknown, delivery_id: placed }].find(withinContract) ?? arrival;
  });
  const within = events.filter(withinContract);
  // Answered whether or not a listener is connected: the Hub logs each
  // event, which a listener that reconnects is sent.
  for (const event of within) await hub(env).broadcast(event);
  return answer(within.length === events.length ? 202 : 400);
}

/**
 * A back-channel logout: its token forwarded whole, as the contract bounds
 * it, under its SHA-256, so a token sent again is the event already stored.
 * It is signed by the identity provider and verified by HQ, so the Worker
 * checks only its shape; one refused here is the provider's to give up on.
 */
export async function logout(request: Request, env: Env, route: Route): Promise<Response> {
  if (request.method !== "POST") return answer(405);
  const length = request.headers.get("Content-Length") ?? "";
  if (!/^\d+$/.test(length)) return answer(411);
  if (Number(length) > LOGOUT_BODY_BYTES) return answer(413);
  const token = new URLSearchParams(await request.text()).get("logout_token") ?? "";
  const arrival: InboundArrival = {
    provider: route.provider,
    event: routes.logout_event,
    delivery_id: new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(token))).toHex(),
    received_at: new Date().toISOString(),
    token,
  };
  if (!token || !withinContract(arrival)) return answer(400);
  await hub(env).broadcast(arrival);
  return answer(202);
}

/** The largest form a logout token within the contract is posted in, each byte percent-encoded at worst. */
const LOGOUT_BODY_BYTES = "logout_token=".length + 3 * arrivalBound("token");
