// The events Worker's ANSWERS binding on HQ's own host, where Analytics
// Engine is Cloudflare's alone: it counts nothing, and the host's journal
// keeps the Worker's own line of each request.
import { WorkerEntrypoint } from "cloudflare:workers";

export default class Answers extends WorkerEntrypoint {
  writeDataPoint() {}
}
