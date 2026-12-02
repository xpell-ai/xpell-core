import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
const packages = JSON.parse(process.argv[2]);
const browserPackages = new Set(["@xpell/ui", "@xpell/3d", "@xpell/xdashboard"]);
for (const name of packages) {
  assert.ok(existsSync(fileURLToPath(import.meta.resolve(name))), name);
  if (!browserPackages.has(name)) assert.ok(Object.keys(await import(name)).length, name);
}
if (packages.includes("@xpell/file-service")) {
  const shared = await import("@xpell/file-service/shared");
  const server = await import("@xpell/file-service/server");
  const client = await import("@xpell/file-service/client");
  assert.equal(shared.FILE_SERVICE_VERSION, "2.1.0");
  assert.equal(shared.XPELL_FILE_REF_VERSION, 1);
  assert.equal(server.FILE_SERVICE_SKILL._version, shared.FILE_SERVICE_VERSION);
  assert.equal(client.FILE_CLIENT_SKILL._version, shared.FILE_SERVICE_VERSION);
}
console.log("Registry package entry points and File Service contract verified.");
