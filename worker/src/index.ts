// HQ's inbound events: providers' webhooks in, their names and declared
// facts out to the host listeners that hold a socket open to the Hub.
//
// Security properties:
// - The Worker holds no route and no credential into HQ. It answers webhooks
//   and holds sockets HQ dials out to, and writes only to its own Hub.
// - A webhook's body is read only when its Content-Length is within the
//   largest its provider sends. Its signature is verified over the raw body,
//   read once, before anything parses it, by the one check every route's
//   scheme goes through (verify.ts), which compares in constant time. A
//   scheme that signs its time is refused outside its window, so a captured
//   request is not accepted again later. A shared secret signs nothing: it
//   proves the sender holds it, and a body it carries, replayed or not, is
//   only a name to forward. A request that fails is answered 401 and never
//   reaches the Hub.
// - A socket is accepted only with the SOCKET_TOKEN bearer, compared in
//   constant time before the upgrade reaches the Hub, and an event reaches
//   only a socket that presented the token the Worker holds now, so a
//   rotation closes every socket opened with the old one.
// - Every event a verified request carries is forwarded, one HQ takes or
//   not: HQ records one it does not take and reads nothing for it. An
//   event's names are forwarded (provider, event, subject, delivery id,
//   time), and, for an event its declaration gives a fact, the text at each
//   of the fact's pointers into the signed body; never the body. A valid
//   sender can make HQ re-read with its own credentials, and show a told
//   state its fact says until that read, never change what HQ read. An
//   event outside the bridge contract's bounds is still sent and answered
//   202, since a refusal is a failed delivery, and holds back every later
//   event of a sender that resends: one whose fact is out of bounds without
//   its fact, one whose names are as an unknown one, which HQ does not
//   take. Only an event with no delivery id within its bound is refused
//   (400).
// - The Hub logs each event it sends, as the socket carries it, for a day at
//   most, so a listener that reconnects is sent what it missed. Only a
//   socket of the current token is sent the log.
// - Every secret is a Worker secret, named by the route that uses it.
// - The same Worker runs on Cloudflare for the senders on the internet and on
//   HQ's own host, in workerd, for the senders beside HQ, and each copy serves
//   only the routes of its own senders (SENDERS), so a route of a sender
//   beside HQ is never answered from the internet.
// - A back-channel logout's token is its own credential, signed by the
//   identity provider: the Worker forwards it whole, within the contract's
//   bound, and HQ verifies it as its own logout view does before it acts.
// - A request is logged as its method, path and status alone, never a header
//   or the body, and counted in Analytics Engine by its path and status alone.
import routes from "./generated/routes.json";
import { bearer, Hub } from "./hub";
import { sameSecret } from "./verify";
import { answer, hub, logout, type Route, webhook } from "./webhook";

export { Hub };

type Handler = (request: Request, env: Env) => Promise<Response>;

/** Each path the copy of the Worker for `senders` answers, by its handler. */
function served(senders: string): Map<string, Handler> {
  const handlers = new Map<string, Handler>();
  for (const route of routes.providers as Route[]) {
    if (route.sender !== senders) continue;
    handlers.set(route.path, (request, env) => webhook(request, env, route));
    if (route.logout_path) handlers.set(route.logout_path, (request, env) => logout(request, env, route));
  }
  return handlers;
}

const ROUTES: Partial<Record<string, Map<string, Handler>>> = { remote: served("remote"), host: served("host") };

/** Whether `header` is `Bearer <token>` for a configured token, compared in constant time. */
async function bearerMatches(header: string | null, token: string): Promise<boolean> {
  const presented = bearer(header);
  return presented !== null && sameSecret(presented, token);
}

async function socket(request: Request, env: Env): Promise<Response> {
  if (request.method !== "GET") return answer(405);
  if (request.headers.get("Upgrade")?.toLowerCase() !== "websocket") return answer(426);
  if (!(await bearerMatches(request.headers.get("Authorization"), env.SOCKET_TOKEN))) return answer(401);
  return hub(env).fetch(request);
}

function answered(request: Request, env: Env, path: string): Promise<Response> | Response {
  if (path === routes.socket) return socket(request, env);
  // A copy given no SENDERS, or one HQ never names, serves no route.
  const handler = ROUTES[env.SENDERS]?.get(path);
  return handler ? handler(request, env) : answer(404);
}

export default {
  async fetch(request, env): Promise<Response> {
    const path = new URL(request.url).pathname;
    const response = await answered(request, env, path);
    // The one record a request leaves in Workers Logs, whose invocation logs
    // are off since they keep the request's headers, the bearer among them.
    console.log({ method: request.method, path, status: response.status });
    // What HQ counts the Worker's answers by, a refused signature among them.
    // The path is the index, so sampling keeps a quiet route's answers whole,
    // and it is always a route's: the Worker runs for its routes alone.
    env.ANSWERS.writeDataPoint({ indexes: [path], blobs: [path], doubles: [response.status] });
    return response;
  },
} satisfies ExportedHandler<Env>;
