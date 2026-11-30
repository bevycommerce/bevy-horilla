/*
 * Bevy look: small markup touches that CSS alone cannot do.
 * - Shows the "Bevy." wordmark in the sidebar header.
 * - The sidebar lock button is hidden (bevy.css), so the sidebar is kept open on wide screens.
 * - Adds the "YOUR WORK" label above the menu.
 * - Marks the top bar so bevy.css can style its icon buttons.
 * Nothing is added to or removed from the menu, and every link keeps working.
 */
(function () {
  function brand() {
    var sidebar = document.getElementById("sidebar");
    if (!sidebar || sidebar.querySelector(".bevy-brand")) return;
    var details = sidebar.querySelector(".oh-sidebar__company-details");
    var holder = details ? details.parentElement : null;
    if (!holder) return;
    var box = document.createElement("div");
    box.className = "bevy-brand oh-sidebar-label";
    var word = document.createElement("div");
    word.className = "bevy-brand__word";
    word.appendChild(document.createTextNode("Bevy"));
    var dot = document.createElement("span");
    dot.textContent = ".";
    word.appendChild(dot);
    var tag = document.createElement("div");
    tag.className = "bevy-brand__tag";
    tag.textContent = "Internal HR Portal";
    box.appendChild(word);
    box.appendChild(tag);
    holder.classList.add("bevy-has-brand");
    holder.appendChild(box);

    var nav = sidebar.querySelector("nav");
    if (nav && !sidebar.querySelector(".bevy-navtitle")) {
      var title = document.createElement("div");
      title.className = "bevy-navtitle oh-sidebar-label";
      title.textContent = "Your work";
      nav.parentElement.insertBefore(title, nav);
    }
  }

  function topbar() {
    var bell = document.querySelector("[data-bevy-topbar], #notificationIcon, .oh-navbar__notification-link");
    var bar = document.getElementById("mainHeader") || (bell ? bell.closest("header, nav") : null);
    if (bar && !bar.classList.contains("bevy-topbar")) bar.classList.add("bevy-topbar");
  }

  // The lock button is hidden, so nobody could unlock the sidebar any more.
  // Someone who unlocked it earlier gets it locked open again (wide screens only).
  function keepSidebarOpen() {
    var btn = document.getElementById("sidebarPinBtn");
    var sidebar = document.getElementById("sidebar");
    if (!btn || !sidebar || sidebar.classList.contains("sidebar-pinned")) return;
    if (window.matchMedia && !window.matchMedia("(min-width: 992px)").matches) return;
    btn.click();
  }

  function run() { brand(); topbar(); keepSidebarOpen(); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", run);
  else run();
  document.addEventListener("htmx:afterSettle", run);
  // keep it open when the window is widened past the breakpoint
  if (window.matchMedia) {
    var wide = window.matchMedia("(min-width: 992px)");
    var onChange = function (e) { if (e.matches) keepSidebarOpen(); };
    if (wide.addEventListener) wide.addEventListener("change", onChange);
    else if (wide.addListener) wide.addListener(onChange);
  }
})();
