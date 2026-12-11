// SPDX-License-Identifier: GPL-3.0-or-later
//
// The browser's PTT confirmation flow (decisions D46, docs/x6100.md blocker 5)
// against a simulated browser: dialog, microphone and tx_request are fakes.

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  MIC_ERROR,
  PRESS_AGAIN,
  createPttGate,
} from "../../src/remoteg90ctl/server/static/ptt-gate.js";

function rig(flags, { answers = [true], micFails = false, micGate = null } = {}) {
  const log = { dialogs: [], sent: [], errors: [], mics: 0 };
  const queue = [...answers];
  const gate = createPttGate({
    flags,
    confirm: (message) => {
      log.dialogs.push(message);
      return queue.length > 0 ? queue.shift() : true;
    },
    onAir: () => "14.074 MHz, 5 W",
    prepareMic: async () => {
      log.mics += 1;
      if (micGate) await micGate;
      if (micFails) throw new Error("denied");
    },
    send: (payload) => log.sent.push(payload),
    showError: (message) => log.errors.push(message),
    audioReady: () => true,
  });
  return { gate, log };
}

const OTHER = { x6100Receive: false, x6100SimTx: false };
const SIM = { x6100Receive: true, x6100SimTx: true };
const HW = { x6100Receive: true, x6100SimTx: false, hardwareTxEnabled: true };

test("cancelling the dialog sends nothing and stays unconfirmed", async () => {
  const { gate, log } = rig(OTHER, { answers: [false, false] });
  await gate.press();
  assert.equal(log.dialogs.length, 1);
  assert.equal(log.dialogs[0],
    `You are transmitting ON THE ANTENNA: 14.074 MHz, 5 W. Continue? ${PRESS_AGAIN}`);
  assert.deepEqual(log.sent, []);
  assert.equal(log.mics, 0);
  assert.equal(gate.confirmed, false);
  assert.equal(gate.held, false);
  await gate.press(); // asked again
  assert.equal(log.dialogs.length, 2);
  assert.deepEqual(log.sent, []);
});

test("confirming sends nothing on that press; the next press transmits", async () => {
  const { gate, log } = rig(OTHER);
  await gate.press();
  assert.equal(gate.confirmed, true);
  assert.deepEqual(log.sent, []);
  assert.equal(log.mics, 0);
  assert.equal(gate.held, false);
  await gate.press();
  assert.deepEqual(log.sent, [{ antenna_confirmed: true }]);
  assert.equal(gate.held, true);
});

test("the dialog is shown once per session", async () => {
  const { gate, log } = rig(OTHER);
  await gate.press();
  await gate.press();
  gate.release();
  await gate.press();
  assert.equal(log.dialogs.length, 1);
  assert.equal(log.sent.length, 2);
});

test("marking the session confirmed (automatic call) skips the dialog", async () => {
  const { gate, log } = rig(OTHER);
  gate.confirmed = true;
  await gate.press();
  assert.equal(log.dialogs.length, 0);
  assert.equal(log.sent.length, 1);
});

test("a microphone failure shows the error and sends nothing", async () => {
  const { gate, log } = rig(OTHER, { micFails: true });
  await gate.press();
  await gate.press();
  assert.deepEqual(log.errors, [MIC_ERROR]);
  assert.equal(MIC_ERROR, "Microphone could not be opened");
  assert.deepEqual(log.sent, []);
  assert.equal(gate.held, false);
});

test("a release while the microphone opens sends nothing", async () => {
  let open;
  const micGate = new Promise((resolve) => (open = resolve));
  const { gate, log } = rig(OTHER, { micGate });
  await gate.press(); // confirm
  const second = gate.press();
  assert.equal(gate.held, true);
  gate.release();
  open();
  await second;
  assert.deepEqual(log.sent, []);
  assert.deepEqual(log.errors, []);
});

test("simulated TX needs no dialog and sends audio_ready only", async () => {
  const { gate, log } = rig(SIM);
  await gate.press();
  assert.equal(log.dialogs.length, 0);
  assert.deepEqual(log.sent, [{ audio_ready: true }]);
});

test("hardware X6100 sends audio_ready and antenna_confirmed after the dialog", async () => {
  const { gate, log } = rig(HW);
  await gate.press();
  assert.equal(log.dialogs.length, 1);
  assert.deepEqual(log.sent, []);
  await gate.press();
  assert.deepEqual(log.sent, [{ audio_ready: true, antenna_confirmed: true }]);
});

test("hardware X6100 stays a no-op unless hardwareTxEnabled", async () => {
  for (const flags of [
    { x6100Receive: true, x6100SimTx: false },
    { x6100Receive: true, x6100SimTx: false, hardwareTxEnabled: false },
  ]) {
    const { gate, log } = rig(flags);
    assert.equal(gate.blocked(), true);
    await gate.press();
    await gate.press();
    assert.equal(log.dialogs.length, 0);
    assert.deepEqual(log.sent, []);
    assert.equal(log.mics, 0);
    assert.equal(gate.held, false);
  }
  assert.equal(rig(HW).gate.blocked(), false);
  assert.equal(rig(SIM).gate.blocked(), false);
  assert.equal(rig(OTHER).gate.blocked(), false);
});
