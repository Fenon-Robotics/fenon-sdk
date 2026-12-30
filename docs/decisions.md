# Decisions

## 2026-11-26 CLI device sessions

The CLI keeps the credential issued by the device grant in the user's private configuration file. The console
exchanges that credential for API JWTs. Each SDK client keeps the JWT in memory and renews it against a monotonic
clock. The stored API URL and the HTTP client's same-origin check constrain where the access token can be sent.
The project header is sent only with a CLI JWT. Explicit keys and environment keys retain precedence.

Local credential edits are serialized and replacements are atomic. Signing in again saves the replacement with the old credential marked for revocation, then revokes the old
session. The next CLI command can finish that revocation if interrupted. Signing out uses the console first, retaining the local credential if the request fails and can be retried.
An API key would outlive the login and could not be revoked from the device list. The console and API must both
support the device exchange before users can sign in with it.

## 2026-12-30 The workstation program reads the motors itself

Decision: `fenon workstation connect` finds the SO-101 arms on this computer and streams their joints to the Console
page in its browser. It talks to the motors with a small reader of its own over `pyserial`, and to the page over one
WebSocket (`websockets`) on `127.0.0.1`. This version only reads: `motors.py` builds no packet but READ.

One reader serves Feetech STS3215 and Hiwonder HX-30HM motors. Hiwonder's LeRobot fork
(`Hiwonder-official/hiwonder-SoArm-101`, `motors/hiwonder/tables.py`) uses Feetech's register table, sign encoding,
protocol and model number (777) for the HX-30HM. The two makes therefore can't be told apart, and needn't be.

Why: LeRobot 0.7.1 brings PyTorch, about 3.1 GB on Linux and 225 MB on a Mac, against 46 MB and 28 MB for this
package. Installing one command should take seconds. A WebSocket carries an origin the browser sets, so one exact
comparison keeps every other site out, without CORS.

Rejected: depending on LeRobot; the browser's own serial access, which works only in Chromium and ends with the tab;
sending joints through Fenon's servers, which would tie arm control to the internet; asking motors one shared question
(SYNC READ), until it is tried on both makes.

Risks: neither make has been tried on real hardware with this reader. A program that opens a board without locking it
is noticed only through `lsof`, before opening. Opening any serial port may restart what is behind it, so only boards
with WCH's USB vendor ID are opened unless the person names one with `--port`.
