// Mount in an authenticated SPMS page. request(path, body, method) returns parsed JSON, defaulting to POST.
let loading;
function loadJitsi(domain, appId) {
  if (!loading) {
    loading = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = `https://${domain}/${appId}/external_api.js`;
      script.onload = () => resolve(window.JitsiMeetExternalAPI);
      script.onerror = () => {
        loading = undefined;
        reject(new Error("Could not load Jitsi. Check your connection and try again."));
      };
      document.head.append(script);
    });
  }
  return loading;
}

export function mountLecture(container, session, userId, request) {
  const host = session.lecturer_id === userId;
  const path = `/api/attendance/sessions/${session.id}`;
  const element = document.createElement("section");
  container.replaceChildren(element);
  const root = element.attachShadow({mode: "open"});
  root.innerHTML = `
    <style>
      :host{display:block;font:15px/1.5 system-ui;color:#152e45}
      header,li{display:flex;align-items:center;justify-content:space-between;gap:12px}
      header{flex-wrap:wrap;padding:12px 0} button{border:0;background:#155b94;color:white;
        font:inherit;font-weight:600;padding:10px 16px;border-radius:6px;cursor:pointer}
      button:disabled{opacity:.6;cursor:wait} #close{background:#a52a33}
      main{display:flex;flex-wrap:wrap;gap:16px} #video{flex:3 1 540px;min-width:0}
      #video:not(:empty){height:clamp(360px,68vh,900px);background:#142332}
      aside{flex:1 1 265px;max-height:68vh;overflow:auto} h3{margin:0}
      ul{padding:0;margin:8px 0} li{border-top:1px solid #dce4ec;padding:10px 0}
      li span{overflow-wrap:anywhere} small{color:#506274;text-align:right}
      li.online small{color:#07654e;font-weight:600} [role=alert]{color:#992333}
    </style>
    <header><strong role="status"></strong><div>
      <button id="join">Join lecture</button>
      <button id="close" hidden>End lecture</button>
    </div></header>
    <div role="alert"></div>
    <main><div id="video"></div><aside hidden><h3></h3><ul></ul></aside></main>`;
  const find = selector => root.querySelector(selector);
  const join = find("#join"), close = find("#close"), status = find("strong");
  const alert = find("[role=alert]");
  let live = session.status === "live";
  let api, timer, joined = false, disposed = false, pending = false;
  const ready = () => {
    close.hidden = !host || !live;
    join.hidden = !live && session.status !== "scheduled";
    join.textContent = live || !host ? "Join lecture" : "Start lecture";
    status.textContent = live ? "Lecture is live" :
      session.status === "scheduled" ? (host ? "Ready to start" : "Join when your lecturer starts") : "Lecture ended";
  };
  ready();

  function render({students, minimum_attendance_percent}) {
    find("aside").hidden = false;
    const count = students.filter(s => s.online).length;
    find("h3").textContent = `${count} of ${students.length} online · ${minimum_attendance_percent}% required`;
    find("ul").replaceChildren(...students.map(student => {
      const item = document.createElement("li");
      const label = document.createElement("span");
      const detail = document.createElement("small");
      label.textContent = [student.name, student.student_number].filter(Boolean).join(" · ");
      const state = student.online ? "Online" : student.first_join ? "Left" : "Not joined";
      item.classList.toggle("online", student.online);
      detail.textContent = `${state}${student.late ? " · Late" : ""} · ${Math.floor(student.seconds / 60)} min${student.qualified ? " · Met" : ""}`;
      item.append(label, detail);
      return item;
    }));
  }

  // Only the signed server callbacks write attendance. This view is read-only.
  async function sync() {
    if (!host || !live || disposed || pending) return;
    pending = true;
    try {
      const roster = await request(path + "/meeting/roster", undefined, "GET");
      if (!live || disposed) return;
      render(roster);
      alert.textContent = roster.receiving_events ? "" : "Waiting for JaaS attendance events…";
      if (roster.status === "completed") {
        live = false;
        disconnect();
        close.hidden = join.hidden = true;
        status.textContent = "Lecture ended · Attendance saved";
      }
    } catch (error) {
      if (live) alert.textContent = "Could not refresh the roster. " + error.message;
    } finally {
      pending = false;
    }
  }

  function disconnect() {
    joined = false;
    clearInterval(timer);
    const previous = api;
    api = undefined;
    previous?.dispose();
  }

  join.onclick = async () => {
    join.disabled = true;
    alert.textContent = "";
    try {
      if (!live && host) {
        await request(path + "/open");
        live = true;
        ready();
      }
      const access = await request(path + "/meeting");
      if (!host) live = true;
      const Jitsi = await loadJitsi(access.domain, access.app_id);
      if (disposed || !live) return;
      const meeting = new Jitsi(access.domain, {
        roomName: access.room_name, jwt: access.jwt, parentNode: find("#video"),
        width: "100%", height: "100%", configOverwrite: {startWithAudioMuted: true}
      });
      api = meeting;
      join.hidden = true;
      status.textContent = "Connecting to lecture…";
      meeting.addListener("videoConferenceJoined", () => {
        if (api !== meeting) return;
        joined = true;
        status.textContent = host ? "Live attendance" : "Attendance is based on time connected";
        if (host) {
          clearInterval(timer);
          timer = setInterval(sync, 10000);
          sync();
        }
      });
      const leave = () => {
        if (api !== meeting) return;
        disconnect();
        if (!live) return;
        ready();
        if (host) {
          status.textContent = "You left the call. Checking attendance…";
          timer = setInterval(sync, 10000);
          sync();
        }
      };
      meeting.addListener("videoConferenceLeft", leave);
      meeting.addListener("readyToClose", leave);
      meeting.addListener("errorOccurred", error => {
        if (error.isFatal) { leave(); alert.textContent = "Meeting disconnected. Please rejoin."; }
      });
    } catch (error) {
      alert.textContent = error.message;
    } finally { join.disabled = false; }
  };

  close.onclick = async () => {
    close.disabled = true;
    try {
      const final = await request(path + "/close");
      live = false;
      close.hidden = join.hidden = find("aside").hidden = true;
      alert.textContent = "";
      status.textContent = `Lecture ended · ${final.present_count} present · ${final.late_count} late · ${final.absent_count} absent · ${final.excused_count} excused`;
      if (joined) {
        clearInterval(timer);
        api.executeCommand("endConference");
        if (api) setTimeout(disconnect, 3000);
      }
      else disconnect();
    } catch (error) { alert.textContent = error.message; }
    finally { close.disabled = false; }
  };

  return () => {
    disposed = true;
    disconnect();
    element.remove();
  };
}
