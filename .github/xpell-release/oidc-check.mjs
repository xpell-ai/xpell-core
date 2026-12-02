import { createPublicKey, verify } from "node:crypto";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const repository = "xpell-ai/xpell-core";
const repoId = "1113800282";
const ownerId = "245213194";
const actor = "fridman-tamir";
const actorId = "37808788";
const ref = "refs/heads/main";
const workflow = `${repository}/.github/workflows/xpell-npm-publish.yml@${ref}`;
const environment = "npm-release";
const issuer = "https://token.actions.githubusercontent.com";
const audience = "npm:registry.npmjs.org";

class ProbeError extends Error {}

function check(ok, message) {
  if (!ok) throw new ProbeError(message);
}

export function validateEvent(env, event, now) {
  const inputs = event.inputs ?? {};
  check(inputs.mode === "probe" && !inputs.vault_commit, "only a capsule-free probe dispatch is accepted");
  check(event.sender?.login === actor && String(event.sender?.id) === actorId &&
    env.GITHUB_ACTOR === actor && env.GITHUB_ACTOR_ID === actorId &&
    env.GITHUB_TRIGGERING_ACTOR === actor && env.GITHUB_RUN_ATTEMPT === "1",
  "dispatch actor or run attempt mismatch");
  check(env.GITHUB_REPOSITORY === repository && env.GITHUB_REPOSITORY_ID === repoId &&
    event.repository?.full_name === repository && String(event.repository?.id) === repoId &&
    String(event.repository?.owner?.id) === ownerId && event.repository.private === false,
  "repository identity mismatch");
  check(env.GITHUB_WORKFLOW_REF === workflow && env.GITHUB_REF === ref &&
    env.GITHUB_REF_PROTECTED === "true" && env.GITHUB_EVENT_NAME === "workflow_dispatch" &&
    env.RUNNER_ENVIRONMENT === "github-hosted", "workflow ref, protection, or runner mismatch");
  check(/^[a-f0-9]{40}$/.test(inputs.workflow_commit ?? "") &&
    inputs.workflow_commit === env.GITHUB_SHA && /^[0-9]+$/.test(env.GITHUB_RUN_ID ?? "") &&
    /^[a-f0-9]{32}$/.test(inputs.activation_id ?? ""), "reviewed commit or run correlation mismatch");
  const deadline = Number(inputs.deadline_epoch);
  check(Number.isSafeInteger(deadline) && deadline > now && deadline - now <= 900,
    "the probe needs an unexpired approval window of up to 15 minutes");
  for (const key of ["XPELL_VAULT_TOKEN", "XPELL_RELEASE_VAULT", "NPM_TOKEN", "NODE_AUTH_TOKEN"]) {
    check(!env[key], "publication or custody credentials must be absent from the probe");
  }
  return inputs;
}

export function verifyJwt(jwt, jwks, env, now) {
  check(typeof jwt === "string" && jwt.length <= 16000, "invalid identity token size");
  const pieces = jwt.split(".");
  check(pieces.length === 3 && pieces.every(part => /^[A-Za-z0-9_-]+$/.test(part)), "invalid signed identity token");
  const [headerPart, claimsPart, signature] = pieces;
  const header = JSON.parse(Buffer.from(headerPart, "base64url"));
  check(header.alg === "RS256" && typeof header.kid === "string", "unexpected signing algorithm");
  const matching = jwks.keys.filter(key => key.kid === header.kid && key.kty === "RSA" && key.alg === "RS256" && key.use === "sig");
  check(matching.length === 1, "GitHub signing key missing or ambiguous");
  const key = createPublicKey({key: matching[0], format: "jwk"});
  check(verify("RSA-SHA256", Buffer.from(`${headerPart}.${claimsPart}`), key, Buffer.from(signature, "base64url")),
    "GitHub token signature did not verify");
  const claims = JSON.parse(Buffer.from(claimsPart, "base64url"));
  check(claims.iss === issuer && claims.aud === audience &&
    Number.isSafeInteger(claims.iat) && Number.isSafeInteger(claims.nbf) && Number.isSafeInteger(claims.exp) &&
    claims.iat <= now + 60 && claims.nbf <= now + 60 && claims.exp > now &&
    claims.exp - claims.iat <= 900 && claims.nbf <= claims.exp, "issuer, audience, or token validity mismatch");
  check(claims.repository === repository && String(claims.repository_id) === repoId &&
    String(claims.repository_owner_id) === ownerId && claims.repository_visibility === "public" &&
    claims.actor === actor && String(claims.actor_id) === actorId, "OIDC repository or actor mismatch");
  check(claims.workflow_ref === workflow && claims.ref === ref &&
    claims.workflow_sha === env.GITHUB_SHA && claims.sha === env.GITHUB_SHA &&
    (claims.job_workflow_ref === undefined || claims.job_workflow_ref === workflow) &&
    (claims.job_workflow_sha === undefined || claims.job_workflow_sha === env.GITHUB_SHA) &&
    claims.runner_environment === "github-hosted" && claims.event_name === "workflow_dispatch" &&
    claims.environment === environment && String(claims.run_id) === env.GITHUB_RUN_ID &&
    String(claims.run_attempt) === "1", "OIDC workflow, runner, or run identity mismatch");
  const legacySubject = `repo:${repository}:environment:${environment}`;
  const immutableSubject = `repo:xpell-ai@${ownerId}/xpell-core@${repoId}:environment:${environment}`;
  check(claims.sub === legacySubject || claims.sub === immutableSubject, "OIDC subject mismatch");
  return { issuer, audience, subject: claims.sub, repository, repositoryId: repoId, actor, actorId,
    workflow, commit: env.GITHUB_SHA, environment, runId: env.GITHUB_RUN_ID,
    runAttempt: 1, runner: "github-hosted", expiresAt: new Date(claims.exp * 1000).toISOString() };
}

async function request(url, headers = {}) {
  const response = await fetch(url, {headers, redirect: "error", signal: AbortSignal.timeout(10_000)});
  check(response.ok, "GitHub OIDC request failed");
  const encoded = await response.text();
  check(encoded.length <= 65_536, "GitHub OIDC response is oversized");
  return JSON.parse(encoded);
}

async function run() {
  const env = process.env;
  const event = JSON.parse(readFileSync(env.GITHUB_EVENT_PATH, "utf8"));
  check(process.version === "v24.23.0", "unexpected probe Node version");
  const inputs = validateEvent(env, event, Math.floor(Date.now() / 1000));
  const endpoint = new URL(env.ACTIONS_ID_TOKEN_REQUEST_URL);
  check(endpoint.protocol === "https:" && endpoint.hostname.endsWith(".actions.githubusercontent.com") &&
    !endpoint.username && !endpoint.password && !endpoint.port && !endpoint.hash &&
    env.ACTIONS_ID_TOKEN_REQUEST_TOKEN, "invalid GitHub OIDC endpoint");
  endpoint.searchParams.set("audience", audience);
  const [result, jwks] = await Promise.all([
    request(endpoint, {Authorization: `Bearer ${env.ACTIONS_ID_TOKEN_REQUEST_TOKEN}`}),
    request(`${issuer}/.well-known/jwks`),
  ]);
  const verified = verifyJwt(result.value, jwks, env, Math.floor(Date.now() / 1000));
  console.log(JSON.stringify({probe: "npm-compatible-github-identity", provenance: "not-requested",
    activationId: inputs.activation_id, triggeringActor: actor, ...verified}));
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  run().catch(error => {
    console.error(error instanceof ProbeError ? error.message : "Unable to verify GitHub OIDC identity");
    process.exitCode = 1;
  });
}
