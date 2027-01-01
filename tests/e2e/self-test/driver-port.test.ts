// Copyright © Advanced Micro Devices, Inc., or its affiliates.
//
// SPDX-License-Identifier: MIT

import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:net";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { SevereServiceError } from "webdriverio";

import { startDriver } from "../harness";

await test("an occupied driver port is fatal to the WebdriverIO launcher", async (t) => {
  const server = createServer((socket) => socket.end()).listen(0, "127.0.0.1");
  t.after(() => {
    server.close();
  });
  await once(server, "listening");
  const address = server.address();
  assert(address && typeof address !== "string");

  // A file cannot be a log directory: this test must never start a driver.
  await assert.rejects(
    startDriver({}, fileURLToPath(import.meta.url), address.port),
    SevereServiceError,
  );
});
