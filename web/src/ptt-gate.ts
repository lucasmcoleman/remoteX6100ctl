// SPDX-License-Identifier: GPL-3.0-or-later
//
// The browser's PTT confirmation flow, free of the DOM so it can be tested.
//
// The first press of a page session asks "You are transmitting ON THE
// ANTENNA ..."; the dialog blocks the page, so a release during it may go
// unseen: confirming only unlocks PTT and transmitting needs a fresh press.
// After that a press opens the microphone and sends tx_request with the
// payload the radio profile needs. Hardware X6100 PTT stays disabled in the
// browser unless `hardwareTxEnabled` is set (nothing sets it yet).

export interface PttGateFlags {
  x6100Receive: boolean;
  x6100SimTx: boolean;
  hardwareTxEnabled?: boolean;
}

export interface PttGateDeps {
  flags: PttGateFlags;
  /** Window.confirm: true when the operator accepts. */
  confirm: (message: string) => boolean;
  /** The text after the frequency and power, e.g. "7.074 MHz, 5 W". */
  onAir: () => string;
  prepareMic: () => Promise<void>;
  send: (payload: Record<string, unknown>) => void;
  showError: (message: string) => void;
  audioReady: () => boolean;
}

export const MIC_ERROR = "Microphone could not be opened";
export const PRESS_AGAIN = "(Then press and hold PTT again.)";

export interface PttGate {
  held: boolean;
  confirmed: boolean;
  /** True while hardware X6100 PTT is disabled: a press does nothing at all. */
  blocked(): boolean;
  /** The once-per-session antenna dialog; true when confirmed. */
  confirmAntenna(then: string): boolean;
  /** A press that has passed the page's scan and call handling. */
  press(): Promise<void>;
  /** Ends the hold and makes any press still opening the microphone stale. */
  release(): void;
}

export function createPttGate(deps: PttGateDeps): PttGate {
  const { flags } = deps;
  const hardwareX6100 = flags.x6100Receive && !flags.x6100SimTx;
  // Each press and release takes a new number. A press whose microphone opens
  // (or fails) after a newer press or release is stale and does nothing:
  // press, release, press again before the first microphone opened must send
  // one tx_request, not two (codex review, job 3095 thread 55).
  let generation = 0;
  const gate: PttGate = {
    held: false,
    // The simulator needs no confirmation of the antenna.
    confirmed: flags.x6100SimTx,
    blocked: () => hardwareX6100 && flags.hardwareTxEnabled !== true,
    confirmAntenna(then: string): boolean {
      if (gate.confirmed) return true;
      gate.confirmed = deps.confirm(
        `You are transmitting ON THE ANTENNA: ${deps.onAir()}. Continue? ${then}`,
      );
      return gate.confirmed;
    },
    async press(): Promise<void> {
      if (gate.blocked()) return;
      if (!gate.confirmed) {
        gate.confirmAntenna(PRESS_AGAIN);
        gate.held = false;
        return;
      }
      gate.held = true;
      const mine = ++generation;
      try {
        await deps.prepareMic();
      } catch {
        if (mine !== generation) return; // a newer press or release owns the hold
        gate.held = false;
        deps.showError(MIC_ERROR);
        return;
      }
      // Released, or pressed again, while the microphone was opening.
      if (mine !== generation || !gate.held) return;
      deps.send(
        flags.x6100SimTx
          ? { audio_ready: deps.audioReady() }
          : hardwareX6100
            ? { audio_ready: deps.audioReady(), antenna_confirmed: true }
            : { antenna_confirmed: true },
      );
    },
    release(): void {
      generation += 1;
      gate.held = false;
    },
  };
  return gate;
}
