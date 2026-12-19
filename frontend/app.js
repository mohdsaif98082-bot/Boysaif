(function () {
  var BACKEND = (window.STEAMHUB_BACKEND_URL || "").replace(/\/+$/, "");
  if (!BACKEND) {
    // Same-origin deploy: keep any subpath prefix (e.g. AoiNetwork serves
    // apps at /<username>/<app>/) so /api, /thumb, /stream stay under it.
    BACKEND = location.pathname.replace(/\/index\.html$/, "").replace(/\/+$/, "");
  }
  var PAGE = 60;
  var state = { q: "", offset: 0, total: 0, loading: false };

  var grid = document.getElementById("grid");
  var statusEl = document.getElementById("status");
  var searchEl = document.getElementById("search");
  var loadMoreBtn = document.getElementById("loadMore");
  var playerSection = document.getElementById("playerSection");
  var player = document.getElementById("player");

  function password() {
    return localStorage.getItem("steamhub_password") || "";
  }
  function apiUrl(path) {
    var url = BACKEND + path;
    var pw = password();
    if (pw) url += (url.indexOf("?") >= 0 ? "&" : "?") + "key=" + encodeURIComponent(pw);
    return url;
  }
  function fmtDuration(sec) {
    if (!sec) return "";
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    var mm = h ? String(m).padStart(2, "0") : String(m);
    return (h ? h + ":" : "") + mm + ":" + String(s).padStart(2, "0");
  }
  function fmtSize(bytes) {
    if (!bytes) return "";
    var units = ["B", "KB", "MB", "GB"], i = 0, n = bytes;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return n.toFixed(n >= 100 ? 0 : 1) + " " + units[i];
  }
  function fmtDate(ts) {
    if (!ts) return "";
    return new Date(ts * 1000).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
  }
  function esc(text) {
    var d = document.createElement("div");
    d.textContent = text || "";
    return d.innerHTML;
  }

  function card(video) {
    var el = document.createElement("article");
    el.className = "card";
    var meta = [fmtDate(video.date), fmtSize(video.file_size)].filter(Boolean).join(" • ");
    el.innerHTML =
      '<div class="thumb-wrap">' +
        '<img loading="lazy" alt="" src="' + apiUrl("/thumb/" + video.id) + '" ' +
        'onerror="this.style.display=\'none\'">' +
        '<div class="play-badge">▶</div>' +
        (video.duration ? '<span class="duration">' + fmtDuration(video.duration) + "</span>" : "") +
      "</div>" +
      '<div class="card-body"><div class="card-title">' + esc(video.title) + "</div>" +
      '<div class="meta">' + esc(meta) + "</div></div>";
    el.addEventListener("click", function () { openVideo(video); });
    return el;
  }

  function openVideo(video) {
    playerSection.hidden = false;
    document.getElementById("playerTitle").textContent = video.title;
    document.getElementById("playerMeta").textContent =
      [fmtDate(video.date), fmtSize(video.file_size), fmtDuration(video.duration)].filter(Boolean).join(" • ");
    var cap = document.getElementById("playerCaption");
    cap.textContent = video.caption && video.caption !== video.title ? video.caption : "";
    player.poster = apiUrl("/thumb/" + video.id);
    player.src = apiUrl("/stream/" + video.id);
    var streamUrl = new URL(apiUrl("/stream/" + video.id), location.href).href;
    var noScheme = streamUrl.replace(/^https?:\/\//, "");
    document.getElementById("vlcBtn").href =
      "intent://" + noScheme + "#Intent;scheme=https;package=org.videolan.vlc;type=video/*;end";
    document.getElementById("mxBtn").href =
      "intent://" + noScheme + "#Intent;scheme=https;package=com.mxtech.videoplayer.ad;type=video/*;end";
    document.getElementById("downloadBtn").href = apiUrl("/stream/" + video.id + "?download=1");
    var isMkv = (video.mime_type || "").indexOf("matroska") >= 0 ||
      /\.mkv$/i.test(video.file_name || "") || /x265|hevc/i.test(video.title || "");
    var note = document.getElementById("formatNote");
    note.hidden = !isMkv;
    if (isMkv) note.textContent =
      "Ye MKV/HEVC movie hai — browser player ise nahi chala pata. " +
      "Neeche VLC ya MX Player wala button dabao, movie bina download kiye wahi chalegi.";
    player.play().catch(function () { /* user can press play */ });
    window.scrollTo({ top: 0, behavior: "smooth" });
    history.replaceState(null, "", "#watch=" + video.id);
  }

  function closeVideo() {
    player.pause();
    player.removeAttribute("src");
    player.load();
    playerSection.hidden = true;
    history.replaceState(null, "", location.pathname);
  }
  document.getElementById("backBtn").addEventListener("click", closeVideo);
  document.getElementById("homeLink").addEventListener("click", function (e) {
    e.preventDefault(); closeVideo(); window.scrollTo({ top: 0, behavior: "smooth" });
  });

  function load(reset) {
    if (state.loading) return;
    state.loading = true;
    if (reset) { state.offset = 0; grid.innerHTML = ""; }
    statusEl.className = "status";
    statusEl.textContent = reset ? "Loading videos..." : "Loading more...";

    var url = apiUrl("/api/videos?limit=" + PAGE + "&offset=" + state.offset +
      (state.q ? "&q=" + encodeURIComponent(state.q) : ""));
    fetch(url)
      .then(function (r) {
        if (r.status === 401) {
          var pw = prompt("This site is password protected. Enter password:");
          if (pw) { localStorage.setItem("steamhub_password", pw); state.loading = false; load(true); }
          throw new Error("Password required");
        }
        if (!r.ok) throw new Error("Server error " + r.status);
        return r.json();
      })
      .then(function (data) {
        state.total = data.total;
        data.videos.forEach(function (v) { grid.appendChild(card(v)); });
        state.offset += data.videos.length;
        loadMoreBtn.hidden = state.offset >= state.total;
        if (state.total === 0) {
          statusEl.textContent = data.scanning
            ? "Channel scan ho raha hai, videos thodi der me aa jayengi..."
            : "Abhi koi video nahi mili. Channel me video dalo, apne-aap aa jayegi.";
        } else {
          statusEl.textContent = state.total + " videos" +
            (data.scanning ? " • channel scan chal raha hai, aur aa rahi hain..." : "");
        }
      })
      .catch(function (err) {
        statusEl.className = "status error";
        statusEl.textContent = "Videos load nahi hui (" + err.message + "). " +
          "Backend chal raha hai aur config.js me backend URL sahi hai, ye check karo.";
      })
      .finally(function () { state.loading = false; });
  }

  loadMoreBtn.addEventListener("click", function () { load(false); });
  var timer = null;
  searchEl.addEventListener("input", function () {
    clearTimeout(timer);
    timer = setTimeout(function () { state.q = searchEl.value.trim(); load(true); }, 350);
  });

  var scanTimer = null;
  function pollStatus() {
    fetch(apiUrl("/api/status"))
      .then(function (r) { return r.json(); })
      .then(function (s) {
        if (s.setup_needed) {
          statusEl.innerHTML = 'Setup baki hai — <a href="' + BACKEND + '/setup" ' +
            'style="color:#ff8a8a;font-weight:700;text-decoration:underline">yahan click karke apni details fill karo</a>';
          return;
        }
        if (s.site_name) {
          document.getElementById("siteName").textContent = s.site_name;
          document.title = s.site_name;
        }
        if (s.error && !s.videos) {
          // Asli wajah yahi dikhao, warna khaali grid dekh kar lagega
          // channel me video hi nahi hai.
          statusEl.className = "status error";
          statusEl.textContent = "Channel padh nahi pa raha: " + s.error +
            " — CHANNEL_ID (-100 wala) aur session wale account ka channel member hona check karo.";
          scanTimer = setTimeout(pollStatus, 8000);
          return;
        }
        if (s.scan_complete && !s.videos && !s.demo) {
          statusEl.className = "status error";
          statusEl.textContent = "Channel" +
            (s.channel_title ? ' "' + s.channel_title + '"' : "") +
            " connect hai, lekin usme koi video nahi mili — CHANNEL_ID sahi channel ka hai, ye check karo.";
          return;
        }
        if (!s.scan_complete && !s.demo) {
          // Old videos abhi aa rahi hain: har poll scan ko aage badhata hai,
          // grid khud refresh hoti rahegi, page band mat karo.
          statusEl.textContent = (s.channel_title ? '"' + s.channel_title + '" se ' : "") +
            s.videos + " videos mil gayi, purani videos abhi aa rahi hain...";
          if (!state.q && state.offset <= PAGE) load(true);
          scanTimer = setTimeout(pollStatus, 6000);
        } else if (scanTimer) {
          clearTimeout(scanTimer); scanTimer = null;
          load(true);
        }
      })
      .catch(function () { scanTimer = setTimeout(pollStatus, 8000); });
  }
  pollStatus();

  load(true);
})();
