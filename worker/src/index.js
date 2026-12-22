/**
 * Cloudflare Worker relay:
 * Receives GitHub push webhooks from yuyudeqiu/bk-bcs, verifies X-Hub-Signature-256,
 * filters feat/* and fix/* branches, and triggers repository_dispatch on yuyudeqiu/bcs-devops.
 *
 * Required Worker secrets/vars:
 *   - WEBHOOK_SECRET : Same secret configured in bk-bcs GitHub Webhook settings
 *   - GH_TOKEN       : Fine-grained GitHub PAT with Contents: Read & Write (or Actions/repo dispatch) on bcs-devops
 *   - DEVOPS_REPO    : e.g. "yuyudeqiu/bcs-devops"
 *   - BRANCH_REGEX   : optional, defaults to "^(feat|fix)/"
 */

const ZERO_SHA = "0000000000000000000000000000000000000000";

function timingSafeEqualHex(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

async function verifySignature(bodyText, signatureHeader, secret) {
  if (!signatureHeader || !signatureHeader.startsWith("sha256=") || !secret) {
    return false;
  }
  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const sig = await crypto.subtle.sign("HMAC", key, encoder.encode(bodyText));
  const computed = [...new Uint8Array(sig)]
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
  const provided = signatureHeader.slice("sha256=".length).toLowerCase();
  return timingSafeEqualHex(computed, provided);
}

export default {
  async fetch(request, env) {
    if (request.method !== "POST") {
      return new Response("Method Not Allowed", { status: 405 });
    }

    const event = request.headers.get("X-GitHub-Event") || "";
    const sigHeader = request.headers.get("X-Hub-Signature-256") || "";
    const rawBody = await request.text();

    const valid = await verifySignature(rawBody, sigHeader, env.WEBHOOK_SECRET);
    if (!valid) {
      return new Response("Invalid signature", { status: 401 });
    }

    if (event === "ping") {
      return new Response("pong", { status: 200 });
    }

    if (event !== "push") {
      return new Response(`Ignored event: ${event}`, { status: 200 });
    }

    let payload;
    try {
      payload = JSON.parse(rawBody);
    } catch {
      return new Response("Invalid JSON", { status: 400 });
    }

    if (payload.deleted || payload.after === ZERO_SHA) {
      return new Response("Ignored branch deletion", { status: 200 });
    }

    const ref = payload.ref || "";
    if (!ref.startsWith("refs/heads/")) {
      return new Response(`Ignored ref: ${ref}`, { status: 200 });
    }

    const branch = ref.slice("refs/heads/".length);
    const branchPattern = new RegExp(env.BRANCH_REGEX || "^(feat|fix)/");
    if (!branchPattern.test(branch)) {
      return new Response(`Ignored branch: ${branch}`, { status: 200 });
    }

    const devopsRepo = env.DEVOPS_REPO || "yuyudeqiu/bcs-devops";
    const ghRes = await fetch(`https://api.github.com/repos/${devopsRepo}/dispatches`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.GH_TOKEN}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "bcs-devops-webhook-relay",
      },
      body: JSON.stringify({
        event_type: "bk-bcs-push",
        client_payload: {
          branch,
          before: payload.before || ZERO_SHA,
          after: payload.after,
          repository: payload.repository?.full_name || "yuyudeqiu/bk-bcs",
          pusher: payload.pusher?.name || "",
        },
      }),
    });

    if (!ghRes.ok) {
      const errText = await ghRes.text();
      return new Response(`GitHub dispatch failed (${ghRes.status}): ${errText}`, {
        status: 502,
      });
    }

    return new Response(
      JSON.stringify({ ok: true, dispatched: branch, after: payload.after }),
      { status: 202, headers: { "Content-Type": "application/json" } }
    );
  },
};
