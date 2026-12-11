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
export const MIC_ERROR = "Microphone could not be opened";
export const PRESS_AGAIN = "(Then press and hold PTT again.)";
export function createPttGate(deps) {
    const { flags } = deps;
    const hardwareX6100 = flags.x6100Receive && !flags.x6100SimTx;
    const gate = {
        held: false,
        // The simulator needs no confirmation of the antenna.
        confirmed: flags.x6100SimTx,
        blocked: () => hardwareX6100 && flags.hardwareTxEnabled !== true,
        confirmAntenna(then) {
            if (gate.confirmed)
                return true;
            gate.confirmed = deps.confirm(`You are transmitting ON THE ANTENNA: ${deps.onAir()}. Continue? ${then}`);
            return gate.confirmed;
        },
        async press() {
            if (gate.blocked())
                return;
            if (!gate.confirmed) {
                gate.confirmAntenna(PRESS_AGAIN);
                gate.held = false;
                return;
            }
            gate.held = true;
            try {
                await deps.prepareMic();
            }
            catch {
                gate.held = false;
                deps.showError(MIC_ERROR);
                return;
            }
            if (!gate.held)
                return; // released while the microphone was opening
            deps.send(flags.x6100SimTx
                ? { audio_ready: deps.audioReady() }
                : hardwareX6100
                    ? { audio_ready: deps.audioReady(), antenna_confirmed: true }
                    : { antenna_confirmed: true });
        },
        release() {
            gate.held = false;
        },
    };
    return gate;
}
