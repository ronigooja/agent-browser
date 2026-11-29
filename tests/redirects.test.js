"use strict";

const assert = require("node:assert/strict");
const {test} = require("node:test");
const {createRedirectObserver} = require("../extension/shared/read-page.js");

const source = "http://example.test/old", intermediate = "https://example.test/step", final = "https://other.test/new";

function observer(trace = false, controlURLs = []) {
  const emit = {}, filters = {};
  const event = name => ({addListener(listener, filter) {
    const key = filter && !filter.types ? `control_${name}` : name;
    filters[key] = filter;
    emit[key] = details => listener({frameId: 0, tabId: 7, url: source, requestId: "a", type: "main_frame", ...details});
  }});
  const api = {webRequest: {onBeforeRequest: event("start"), onBeforeRedirect: event("redirect"),
    onCompleted: event("done"), onErrorOccurred: event("error")}, webNavigation: {onCommitted: event("commit")}};
  const attempt = createRedirectObserver(api, value => {
    try { const url = new URL(value); return /^https?:$/.test(url.protocol) && !url.username && !url.password ? url : null; }
    catch (_) { return null; }
  }, () => trace, controlURLs)(source);
  return {emit, attempt, filters};
}

test("type-filter control only traces the fixture main frame and cannot prove a redirect", t => {
  const {emit, attempt, filters} = observer(true, [source]);
  t.after(() => attempt.stop());
  assert.deepEqual(filters.start.types, ["main_frame"]);
  assert.deepEqual(filters.control_start, {urls: [source]});
  emit.control_start({});
  attempt.attach(7);
  emit.control_redirect({type: "image", statusCode: 302, redirectUrl: final});
  emit.control_redirect({url: intermediate, statusCode: 302, redirectUrl: final});
  emit.control_redirect({statusCode: 302, redirectUrl: final});
  emit.control_done({});
  emit.commit({url: final, documentId: "initial"});
  assert.deepEqual(attempt.traceSnapshot(), ["control:registered", "control_start:unbound", "control_redirect:matched",
    "control_done:matched", "commit:matched"]);
  assert.deepEqual(attempt.inspect(final, "initial"), {failed: true, reason: "redirect_not_observed"});
});

test("diagnostics see filtered and late events without changing the first rejection", t => {
  const {emit, attempt} = observer(true);
  t.after(() => attempt.stop());
  emit.start({});
  attempt.attach(7);
  emit.redirect({frameId: 5, statusCode: 302, redirectUrl: final});
  emit.commit({url: final, documentId: "initial"});
  const first = attempt.inspect(final, "initial");
  const before = attempt.traceSnapshot();
  emit.redirect({statusCode: 302, redirectUrl: final});
  assert.deepEqual(first, {failed: true, reason: "redirect_not_observed"});
  assert.deepEqual(before, ["start:unbound", "redirect:other_frame", "commit:matched"]);
  assert.deepEqual(attempt.traceSnapshot(), [...before, "redirect:matched"]);
  assert.equal(attempt.inspect(final, "initial").reason, "redirect_event_rejected");
});

test("correlates chained 301/302 events in a newly created tab, even before the create reply", t => {
  for (const webkit of [false, true]) {
    const {emit, attempt} = observer();
    t.after(() => attempt.stop());
    emit.start({});
    emit.redirect({statusCode: 301, redirectUrl: intermediate});
    emit.redirect({url: webkit ? source : intermediate, statusCode: 302, redirectUrl: final});
    attempt.attach(7);
    emit.commit({url: final, documentId: "initial"});
    assert.deepEqual(attempt.inspect(final, "initial"), {pending: true, reason: "completion_pending"});
    emit.done({url: webkit ? source : final});
    assert.deepEqual(attempt.inspect(final, "initial"), {url: final, redirected: true, documentId: "initial"});
    emit.start({url: final, requestId: "manual"});
    assert.deepEqual(attempt.inspect(final, "initial"), {failed: true, reason: "request_start_rejected"});
  }
});

test("wrong tab, client redirect, or a different document does not prove HTTP redirection", t => {
  for (const scenario of ["wrong-tab", "client", "document"]) {
    const {emit, attempt} = observer();
    t.after(() => attempt.stop());
    attempt.attach(7);
    emit.start({});
    emit.redirect({tabId: scenario === "wrong-tab" ? 8 : 7, statusCode: 302, redirectUrl: final});
    emit.done({url: final});
    emit.commit({url: final, documentId: "initial", transitionQualifiers: scenario === "client" ? ["client_redirect"] : []});
    const reason = {"wrong-tab": "completion_url_mismatch", client: "commit_rejected", document: "committed_document_mismatch"}[scenario];
    assert.deepEqual(attempt.inspect(final, scenario === "document" ? "replacement" : "initial"), {failed: true, reason});
  }
});

test("distinguishes missing request start from missing redirect evidence", t => {
  const missingStart = observer(), missingRedirect = observer();
  t.after(() => { missingStart.attempt.stop(); missingRedirect.attempt.stop(); });
  missingStart.attempt.attach(7);
  missingStart.emit.redirect({statusCode: 302, redirectUrl: final});
  assert.deepEqual(missingStart.attempt.inspect(final, "initial"), {failed: true, reason: "request_start_missing"});
  missingRedirect.attempt.attach(7);
  missingRedirect.emit.start({});
  missingRedirect.emit.commit({url: final, documentId: "initial"});
  assert.deepEqual(missingRedirect.attempt.inspect(final, "initial"), {failed: true, reason: "redirect_not_observed"});
});
