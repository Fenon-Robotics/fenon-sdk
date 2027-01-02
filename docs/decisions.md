# Decisions

## 2026-12-31 A robot arm copies the arm in hand, and takes are recorded on the person's computer

Decision: from the Console, a robot arm may copy the arm a person holds, and what both do is recorded with up to
five USB cameras. The follow rules are SO101-Studio's, made stricter:

- Motors stay off until every joint agrees within 200 ticks (18 degrees) and the robot arm is inside its calibrated
  range. Each motor is told to stay where it is, and is checked again just before it switches on.
- It speeds up over 1.5 s, to 1800 ticks a second at most. The motors get a limit of their own (2000), put back
  afterwards, and a goal never runs more than 300 ticks ahead of its joint, so a blocked arm doesn't snap free.
- It stops and holds when the page goes quiet for 2 s, closes, or the arm in hand stops answering for 0.2 s. It never
  starts again by itself, and an unplug always ends it.
- Each joint is read, then told its next goal, and its answer is checked for a fault before the next joint. The wrist roll
  keeps 300 ticks clear of its encoder's zero, where a motor would go back the long way round; pushed across it anyway,
  it holds where it is. A joint that loses its power while its motor still answers ends the copying at once: the others
  keep their last goal, and the page says the arm was lost. Its power comes in the same answer as its position, so a round
  takes no longer for it, and a Stop is looked for before every reading.
- Copying starts only between two arms placed as a pair at that moment, with a picture from every placed camera until
  the motors are on. Losing one, or the page, before that ends the start for good, so the motors never come on by
  themselves when the picture is back. A write that wasn't allowed ends the start.
- Stopping works from any page at any moment, for every arm that may be powered: it tries every motor even when one is silent, and is remembered for an
  arm that is unplugged. Ending the program switches off every arm it switched on before
  it waits for anything else, or names the ones it couldn't. An arm something else switched on, before the
  start or while it lines up, never starts copying, and stays on at the end, since nobody asked us to drop it: the terminal says so while it runs and names it at
  the end. Stop arms switches it off, and then it can start.
  The program knows this joint by joint: one seen off is no longer ours, so if something else switches it back on, it
  keeps its goal and its power while the others are switched off.
  Each joint confirmed off is forgotten at once, even if the cable fails before the next. An arm joins only with power on
  every joint, and Stop arms reaches
  every arm that answers, whatever its last look said. Only the switching off it asked for can end it, never a look at the
  power, and it goes before the readings still to come.
- Stop, the page and the cameras are asked last, right before each joint is told anything, and a start that is over tells
  neither of its two arms anything more.

A take has 30 moments a second. An arm and a camera run on their own clocks, so each moment takes the latest reading of
each, at most 0.2 s old and never the same one more than five times running. When one can't keep that up the take ends there and says why. Takes are folders in `~/Fenon/Takes/<project>`:
motor ticks with the arm's calibrated ranges, and one MP4 per camera.

Why: training needs what the robot did, what it was told and what the cameras saw at the same moment. Holding, not
letting go, is the safe answer to a lost page or cable, because a raised arm drops when its motors switch off. Unlike
Studio, the grippers are matched by how far each is open, since the handle and the jaw turn over different ranges, and
the wrist roll waits at its end instead of turning back a whole turn. PyAV is now 17.1 or newer: the first version that
can list a computer's cameras.

Rejected alternatives: cameras through the browser, whose pictures come on another clock and which a hidden tab slows
down; OpenCV, a second video library beside PyAV; a new picture for every moment, which no USB camera can promise;
LeRobot's own file format on disk, which needs pyarrow (about 40 MB) on every computer, when the export for training
can write it.

Risks: not yet tried on real arms or a real camera. If the program is killed rather than ended, the motors stay on in
their last pose until someone lets the arm go. Two cameras of the same model are told apart only by the order the
computer lists them, so the person has to check the pictures.

## 2026-11-26 CLI device sessions

The CLI keeps the credential issued by the device grant in the user's private configuration file. The console
exchanges that credential for API JWTs. Each SDK client keeps the JWT in memory and renews it against a monotonic
clock. The stored API URL and the HTTP client's same-origin check constrain where the access token can be sent.
The project header is sent only with a CLI JWT. Explicit keys and environment keys retain precedence.

Local credential edits are serialized and replacements are atomic. Signing in again saves the replacement with the old credential marked for revocation, then revokes the old
session. The next CLI command can finish that revocation if interrupted. Signing out uses the console first, retaining the local credential if the request fails and can be retried.
An API key would outlive the login and could not be revoked from the device list. The console and API must both
support the device exchange before users can sign in with it.

## 2026-12-30 Piper arms are listened to over CAN, never spoken to

Decision: `fenon workstation connect` also finds AgileX Piper arms. A Piper repeats its joint angles by itself, so
`can.py` has no way to send a message at all: a link has only `receive` and `close`. Linux uses the kernel's CAN socket;
macOS has no driver for these adapters, so we speak the `gs_usb` protocol over USB with `pyusb` and the libusb that
`libusb-package` carries (macOS only, about 70 kB). The adapter runs in normal mode, not listen-only: it has to
acknowledge messages, or an arm alone with it would never get one through.

AgileX's usual pair shares one bus. The robot arm reports in `0x2A5` to `0x2A8`. An arm set up to be held moves its own
reports up and sends the same values as commands (AgileX's note on `0x470`), so one adapter can be two arms:
`piper-<serial>`, and the same with `-held`. Each of these streams is decoded on its own; a pose never mixes two.

Old positions are never live. Each read takes everything that has arrived, with its age: the kernel's own timestamp on
Linux, and on macOS nothing older than what a small adapter holds, which is thrown away if nobody read it for 0.1 s. A pose
needs all three joint messages within 50 ms of each other and is good for half a second from the oldest, checked again when
the page asks. The gripper goes by its own message, and is left out when that is stale or set to report an angle. Each
`State` arm says its `kind`; a Piper's joints are degrees and its gripper millimetres.

CAN and serial boards are searched for on their own threads, so a slow adapter can't hold up an SO-101. On macOS the
adapter is claimed before anything is sent to it, so one that another program uses is left as it is.

Rejected: AgileX's `piper_sdk` (needs `python-can` and a system libusb, and its interface can also move the arm); asking for
administrator rights to switch a Linux interface on (we print the command instead).

Limits: tried with a pretend pair, a Linux kernel's virtual CAN bus and a fake USB adapter, **never a real Piper**. Another
program that commands an arm on the same bus looks like an arm being held. Any `gs_usb` adapter plugged in is opened at
1 Mbit/s when the command runs, so unplug one that belongs to something else. A Piper isn't calibrated here: it keeps its
own zero.

## 2026-12-30 Calibration writes nothing before Save, and checks itself

Decision: `calibration.py` follows LeRobot's steps (middle pose, then every joint end to end) but works the values out
from readings. LeRobot resets the offsets as soon as the middle pose is set; here only the motors' torque is switched off
until the person saves. The rules of a save:

1. The old values go into `~/.config/fenon/calibration/previous/` and a record in `pending/` before the first write. The
   record goes when the arm holds one whole calibration, so a save cut short is found on the next run.
2. Every write is read back; a reply alone proves nothing, and a lost one is harmless. A motor that reports a fault isn't
   trusted.
3. Each motor gets a trial offset of +500 and then -500 ticks first, and its position must move by exactly that; a nudge
   is tried again, up to three times. This settles on the arm itself what one of Hiwonder's register tables disputes: what 0x1F does.
4. If anything differs, every motor gets its old values back. How it ended is `saved`, `unwritten`, `restored` or
   `unfinished`, kept until its page is done with it. The arm itself stays unfinished until it is
   calibrated again; that is read from the records on disk, so it shows with the arm unplugged too.
5. A page names its attempt, and only that page's connection can steer it. Leaving cancels it at once unless the save has begun; then it
   runs to its end, and Ctrl-C waits for it.

The result is also a file in LeRobot's format, `~/.config/fenon/calibration/<arm>.json`. The operating mode isn't touched. A
board without a serial number of its own can't be calibrated: its record couldn't be matched to it after a restart.

Reason: a cancelled calibration, a closed page or a pulled cable must not leave an arm half calibrated without saying so.

Rejected: LeRobot's order (leaves new offsets with no ranges when cancelled); depending on LeRobot (about 3 GB on Linux);
switching torque back on afterwards (the arm would jump to its last goal); restoring by itself on the next run (it would
write to an arm nobody asked it to touch).

Limits: tried on pretend arms only.

## 2026-12-30 The gripper's range comes from its own motor

Decision: each arm's `State` carries `gripper_range`, the closed and open ticks held in the gripper motor's minimum and
maximum position limits (registers 9 and 11), or `null` when they are the factory's whole turn, equal, reversed or past
4095. It is read once each time an arm starts answering, so a new calibration shows after the arm reconnects, stops
answering for a moment, or the command restarts. `LINK_VERSION` stays 1: an older page ignores the field.

Reason: grippers are mounted at different angles, so one fixed range drew some jaws through each other (first office check
on real arms). LeRobot's calibration writes the range it measured into the motors, so nobody has to type it or find a file.

Rejected: reading LeRobot's calibration file (named by the person, and it may be on another computer); typing the numbers
in the Console; guessing the range from how far the gripper has moved so far.

Risk: an arm calibrated only in SO101-Studio may hold no range, and then the Console uses its usual one.

## 2026-12-30 The workstation command opens its own Console page

Decision: `fenon workstation connect` opens `/<workspace ID>/<project ID>/workstations/this-computer` once the link is
listening. A page left open from last time retries every second, so the command waits 2.5 seconds and opens nothing when
one says it is showing this project's arms; the Workstations list, or another project's tab, doesn't count. Its sign-in link adds `for=workstation` and the project, which only choose the approval page's words.

Why: the person has nothing to look up or type. Public IDs keep working when a workspace or project is renamed.

Rejected: always opening a page, which leaves a new tab on every run; sending the page's address from the Console.

## 2026-12-30 The workstation program reads the motors itself

Decision: `fenon workstation connect` finds the SO-101 arms on this computer and streams their joints to the Console
page in its browser. It talks to the motors with a small reader of its own over `pyserial`, and to the page over one
WebSocket (`websockets`) on `127.0.0.1`. This version only reads: `motors.py` builds no packet but READ.

One reader serves Feetech STS3215 and Hiwonder HX-30HM motors. Hiwonder's LeRobot fork
(`Hiwonder-official/hiwonder-SoArm-101`, `motors/hiwonder/tables.py`) uses Feetech's register table, sign encoding,
protocol and model number (777) for the HX-30HM. The two makes therefore can't be told apart, and needn't be.

Both makes' motor boards use the same USB chip (`1a86:55d3`, WCH CH343), so only that chip is opened by itself;
`--port` names any other board. Before opening, `/proc` (Linux) or `lsof` (macOS) says whether a program has it.

Why: LeRobot 0.7.1 brings PyTorch, about 3.1 GB on Linux and 225 MB on a Mac, against 46 MB and 28 MB for this
package. Installing one command should take seconds. A WebSocket carries an origin the browser sets, so one exact
comparison keeps every other site out, without CORS.

Rejected: depending on LeRobot; the browser's own serial access, which works only in Chromium and ends with the tab;
sending joints through Fenon's servers, which would tie arm control to the internet; asking motors one shared question
(SYNC READ), until it is tried on both makes.

Risks: neither make has been tried on real hardware with this reader. Hiwonder's fork assumes 777 instead of asking
the motor, and its leader arms use another motor (HX-10HM), so a real Hiwonder arm may report another number; the
terminal prints what an unsupported arm reported. Opening a serial port may restart what is behind it, and the CH343 is
sold on a few other boards too. A program run by another user can't be seen before opening.
