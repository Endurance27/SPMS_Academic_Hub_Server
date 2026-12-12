import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {test} from "node:test";

const source = await readFile(new URL("../app/static/lecture.js", import.meta.url));
const {mountLecture} = await import("data:text/javascript;base64," + source.toString("base64"));

test("lecturer reads server roster and ends lecture, student only joins", async () => {
  const controls = {};
  const element = () => ({
    attachShadow: () => ({querySelector: key => controls[key] ??= {replaceChildren() {}}}),
    append() {}, remove() {}, replaceChildren() {}, classList: {toggle() {}}
  });
  global.document = {createElement: element, head: {append: script => { assert.equal(script.src, "https://8x8.vc/app/external_api.js"); script.onload(); }}};
  let events, ended;
  global.window = {JitsiMeetExternalAPI: class {
    constructor(domain, options) {
      assert.equal(domain, "8x8.vc");
      assert.equal(options.roomName, "app/room");
      assert.equal(options.jwt, "signed");
      events = {};
    }
    addListener(name, callback) { events[name] = callback; }
    executeCommand(command) { ended = command; events.videoConferenceLeft(); }
    dispose() {}
  }};
  const calls = [];
  const request = async (path, body, method = "POST") => {
    calls.push([path, body, method]);
    if (path.endsWith("/meeting")) return {app_id: "app", room_name: "app/room", domain: "8x8.vc", jwt: "signed"};
    if (path.endsWith("/close")) return {present_count: 1};
    return {students: [], minimum_attendance_percent: 75};
  };
  const session = {id: "session", lecturer_id: "host", status: "scheduled"};
  const mount = user => mountLecture(element(), session, user, request);
  const cleanup = mount("host");
  await controls["#join"].onclick();
  assert.ok(calls[0][0].endsWith("/open"));
  events.videoConferenceJoined();
  await new Promise(setImmediate);
  assert.deepEqual(calls.at(-1), ["/api/attendance/sessions/session/meeting/roster", undefined, "GET"]);
  assert.equal(events.participantJoined, undefined);
  await controls["#close"].onclick();
  assert.equal(ended, "endConference");
  assert.match(controls.strong.textContent, /1 present/);
  cleanup();
  calls.length = 0;
  const unmount = mount("student");
  await controls["#join"].onclick();
  events.videoConferenceJoined();
  assert.equal(events.participantJoined, undefined);
  assert.deepEqual(calls, [["/api/attendance/sessions/session/meeting", undefined, "POST"]]);
  unmount();
});
