"use strict";

// Search / filter / sort for the want-to-read page. Unlike the index, the
// cards here are server-rendered (so the page works without JavaScript); each
// carries data-* attributes, and this script only hides and reorders them.

const listEl = document.getElementById("list");
const emptyEl = document.getElementById("empty");
const searchEl = document.getElementById("search");
const tagBtnEl = document.getElementById("tag-btn");
const tagBtnLabelEl = document.getElementById("tag-btn-label");
const tagMenuEl = document.getElementById("tag-menu");
const tagModeEl = document.getElementById("tag-mode");
const sortEl = document.getElementById("sort");
const tagBoxes = tagMenuEl
  ? Array.from(tagMenuEl.querySelectorAll('input[type="checkbox"]'))
  : [];

const DEFAULT_SORT = "added";

const CARDS = Array.from(listEl.children).map((el) => ({
  el,
  order: Number(el.dataset.order),
  title: el.dataset.title,
  author: el.dataset.author,
  tags: JSON.parse(el.dataset.tags || "[]"),
  pages: el.dataset.pages ? Number(el.dataset.pages) : null,
  search: el.dataset.search,
}));

// Books without a page count sort last in either direction.
function byPages(dir) {
  return (a, b) => {
    if (a.pages === b.pages) return a.order - b.order;
    if (a.pages === null) return 1;
    if (b.pages === null) return -1;
    return dir * (a.pages - b.pages);
  };
}

const SORTERS = {
  added: (a, b) => a.order - b.order,
  title: (a, b) => a.title.localeCompare(b.title),
  author: (a, b) => a.author.localeCompare(b.author) || a.title.localeCompare(b.title),
  shortest: byPages(1),
  longest: byPages(-1),
};

// With no tags selected the filter is a no-op; otherwise the mode select
// decides how a book's tags must relate to the selected set.
const TAG_FILTERS = {
  any: (tags, sel) => sel.some((t) => tags.includes(t)),
  all: (tags, sel) => sel.every((t) => tags.includes(t)),
  none: (tags, sel) => !sel.some((t) => tags.includes(t)),
};

function selectedTags() {
  return tagBoxes.filter((box) => box.checked).map((box) => box.value);
}

function updateUrl() {
  const params = new URLSearchParams();
  const q = searchEl.value.trim();
  if (q) params.set("q", q);
  const tags = selectedTags();
  if (tags.length) {
    params.set("tags", tags.join(","));
    if (tagModeEl.value !== "any") params.set("mode", tagModeEl.value);
  }
  if (sortEl.value && sortEl.value !== DEFAULT_SORT) params.set("sort", sortEl.value);
  const qs = params.toString();
  history.replaceState(null, "", qs ? "?" + qs : location.pathname);
}

function render() {
  // Every word of the query must appear somewhere, in any order, so
  // "caro moses" finds The Power Broker.
  const words = searchEl.value.toLowerCase().split(/\s+/).filter(Boolean);
  const sel = selectedTags();
  const tagMatch = TAG_FILTERS[tagModeEl.value] || TAG_FILTERS.any;

  updateUrl();
  tagBtnLabelEl.textContent = sel.length ? `Tags · ${sel.length}` : "Tags";

  const sorted = CARDS.slice().sort(SORTERS[sortEl.value] || SORTERS[DEFAULT_SORT]);
  let shown = 0;
  for (const b of sorted) {
    const match =
      (!sel.length || tagMatch(b.tags, sel)) &&
      words.every((w) => b.search.includes(w));
    b.el.hidden = !match;
    // Also hide inline: the cards are display:flex, which beats [hidden]
    // unless the stylesheet says otherwise, and a stale cached style.css
    // wouldn't — leaving every card on screen whatever the search.
    b.el.style.display = match ? "" : "none";
    if (match) shown++;
    listEl.appendChild(b.el); // re-append in sorted order
  }
  emptyEl.hidden = shown > 0 || CARDS.length === 0;
}

if (searchEl) {
  // The tag multiselect is a disclosure: the button reveals a panel of native
  // checkboxes. The `hidden` attribute keeps the closed panel out of both the
  // tab order and the accessibility tree.
  const setTagMenuOpen = (open) => {
    tagMenuEl.hidden = !open;
    tagBtnEl.setAttribute("aria-expanded", String(open));
  };

  tagBtnEl.addEventListener("click", () => setTagMenuOpen(tagMenuEl.hidden));

  document.addEventListener("click", (ev) => {
    if (!tagMenuEl.hidden && !ev.target.closest(".multiselect")) setTagMenuOpen(false);
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !tagMenuEl.hidden) {
      setTagMenuOpen(false);
      tagBtnEl.focus();
    }
  });

  tagMenuEl.addEventListener("change", render);
  [searchEl, tagModeEl, sortEl].forEach((el) => el.addEventListener("input", render));

  // Restore state from URL query params on load.
  const params = new URLSearchParams(location.search);
  if (params.has("q")) searchEl.value = params.get("q");
  if (params.has("tags")) {
    const want = new Set(params.get("tags").split(","));
    tagBoxes.forEach((box) => { box.checked = want.has(box.value); });
  }
  if (params.has("mode")) tagModeEl.value = params.get("mode");
  if (params.has("sort")) sortEl.value = params.get("sort");

  render();
}
