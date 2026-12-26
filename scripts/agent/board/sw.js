"use strict";

// The server fills in a hash of all assets, so a changed file makes a new worker and a new cache.
const CACHE = "board-@VERSION@";
const SHELL = ["/board/", "/board/app.js", "/board/app.css", "/board/manifest.webmanifest",
  "/board/icons/icon-180.png", "/board/icons/icon-192.png", "/board/icons/icon-512.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE)
    .then((cache) => cache.addAll(SHELL.map((path) => new Request(path, { cache: "reload" }))))
    .then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys()
    .then((names) => Promise.all(names.filter((name) => name.startsWith("board-") && name !== CACHE).map((name) => caches.delete(name))))
    .then(() => self.clients.claim()));
});

// Anything that is not named above, so every card, log and login, goes to the network without passing here.
self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin || url.search || !SHELL.includes(url.pathname)) return;
  event.respondWith(caches.open(CACHE).then((cache) => cache.match(url.pathname)).then((found) => found || fetch(event.request)));
});
