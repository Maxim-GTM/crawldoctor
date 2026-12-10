/**
 * Tally embed submissions (mechanism level).
 *
 * Runs the REAL app/static/tracker.js inside jsdom and posts it the messages a Tally embed sends
 * its host page (developers.tally.so/widgets/events): a JSON string
 *   {"event": "Tally.FormSubmitted", "payload": {id, respondentId, formId, formName, createdAt, fields}}
 * Checks that:
 *   1. a submission from https://tally.so, sent by an iframe on the page, becomes one form_submit
 *      keyed by question title, with action "tally:<formId>";
 *   2. the same submission posted twice is recorded once;
 *   3. messages from any other origin, from no iframe on the page, other Tally events and
 *      non-string data are ignored;
 *   4. a page without a Tally iframe records nothing.
 *
 * Run: node tests/test_tally_embed.js   (uses jsdom from frontend/node_modules)
 */
const fs = require('fs');
const path = require('path');
const { webcrypto } = require('crypto');
const { JSDOM, VirtualConsole } = require(path.join(__dirname, '..', 'frontend', 'node_modules', 'jsdom'));

const SRC = fs.readFileSync(path.join(__dirname, '..', 'app', 'static', 'tracker.js'), 'utf8')
  .replace(/__TID__/g, JSON.stringify('t'))
  .replace(/__PAGE_URL__/g, JSON.stringify(''))
  .replace(/__VISIT_ID__/g, 'null');

const EDGE_URL = 'https://www.getmaxim.ai/edge/request-access';
const TALLY = 'https://tally.so';

let failures = 0;
function check(name, cond) {
  console.log((cond ? '  PASS  ' : '  FAIL  ') + name);
  if (!cond) failures++;
}

function makePage(url, html) {
  const vc = new VirtualConsole();
  const dom = new JSDOM(html, { url, runScripts: 'outside-only', virtualConsole: vc });
  const w = dom.window;
  w.crypto = webcrypto;
  const sent = [];
  w.fetch = function (u, opts) {
    try { sent.push({ url: u, body: JSON.parse(opts.body) }); } catch (_) {}
    return Promise.resolve({ ok: true, status: 200 });
  };
  w.eval(SRC);
  w.document.dispatchEvent(new w.Event('DOMContentLoaded'));
  return { w, sent, submits: () => sent.filter((e) => e.body.event_type === 'form_submit') };
}

function submitted(over) {
  return JSON.stringify({
    event: 'Tally.FormSubmitted',
    payload: Object.assign({
      id: 'sub_123', respondentId: 'resp_456', formId: 'aQzaGb', formName: 'Bifrost EDGE',
      createdAt: '2026-12-11T10:00:00.000Z',
      fields: [
        { id: 'f1', title: 'Your name', type: 'INPUT_TEXT', answer: { value: 'Jane Doe', raw: 'Jane Doe' } },
        { id: 'f2', title: 'Your email address (work email)', type: 'INPUT_EMAIL',
          answer: { value: 'jane@acme.com', raw: 'jane@acme.com' } },
        { id: 'f3', title: 'Company name', type: 'INPUT_TEXT', answer: { value: 'Acme', raw: 'Acme' } },
        { id: 'f4', title: 'Which of these coding harnesses does your company use?', type: 'CHECKBOXES',
          answer: { value: ['Claude Code', 'Cursor'], raw: ['opt1', 'opt2'] } },
        { id: 'f5', title: 'utm_source', type: 'HIDDEN_FIELDS', answer: { value: 'linkedin', raw: 'linkedin' } },
        { id: 'f6', title: 'Anything else?', type: 'TEXTAREA', answer: { value: '', raw: '' } },
      ],
    }, over || {}),
  });
}

function post(page, data, origin, source) {
  page.w.dispatchEvent(new page.w.MessageEvent('message', { data, origin, source }));
}

const EDGE_HTML = `<!doctype html><html><body>
  <iframe id="edge-request-tally" src="about:blank"></iframe>
  <iframe id="other" src="about:blank"></iframe>
</body></html>`;

console.log('# Edge page with a Tally embed');
const edge = makePage(EDGE_URL, EDGE_HTML);
const tallyFrame = edge.w.document.getElementById('edge-request-tally').contentWindow;

post(edge, JSON.stringify({ event: 'Tally.FormLoaded', payload: { formId: 'aQzaGb' } }), TALLY, tallyFrame);
post(edge, JSON.stringify({ event: 'Tally.FormPageView', payload: { formId: 'aQzaGb', page: 2 } }), TALLY, tallyFrame);
check('FormLoaded / FormPageView record nothing', edge.submits().length === 0);

post(edge, submitted(), 'https://evil.example', tallyFrame);
post(edge, submitted(), 'https://tally.so.evil.example', tallyFrame);
check('a FormSubmitted from another origin is ignored', edge.submits().length === 0);

post(edge, submitted(), TALLY, null);
post(edge, submitted(), TALLY, edge.w);
check('a FormSubmitted not sent by an iframe on the page is ignored', edge.submits().length === 0);

post(edge, JSON.parse(submitted()), TALLY, tallyFrame);
check('non-string message data is ignored', edge.submits().length === 0);

post(edge, submitted(), TALLY, tallyFrame);
const [ev] = edge.submits();
check('a Tally submission becomes one form_submit', edge.submits().length === 1);
const d = (ev && ev.body.data) || {};
check('sent to /track/event', !!ev && /\/track\/event\?tid=t$/.test(ev.url));
check('page_url is the host page', !!ev && ev.body.page_url === EDGE_URL);
check('action is tally:<formId>', d.action === 'tally:aQzaGb');
check('id is the iframe id, name the form name', d.id === 'edge-request-tally' && d.name === 'Bifrost EDGE');
check('email kept under its question title', d.form_values && d.form_values['Your email address (work email)'] === 'jane@acme.com');
check('name kept under its question title', d.form_values && d.form_values['Your name'] === 'Jane Doe');
check('checkbox answers joined', d.form_values && d.form_values['Which of these coding harnesses does your company use?'] === 'Claude Code, Cursor');
check('hidden fields and empty answers left out', d.form_values && !('utm_source' in d.form_values) && !('Anything else?' in d.form_values));
check('filled_fields counts the kept answers', d.filled_fields === 4);
check('tracking_method javascript, source tally_embed', d.tracking_method === 'javascript' && d.source === 'tally_embed');
check('Tally ids kept', d.tally && d.tally.form_id === 'aQzaGb' && d.tally.submission_id === 'sub_123' && d.tally.respondent_id === 'resp_456');
check('cid sent', !!ev && typeof ev.body.cid === 'string' && ev.body.cid.length > 10);

post(edge, submitted(), TALLY, tallyFrame);
check('the same submission posted again is recorded once', edge.submits().length === 1);

post(edge, submitted({ id: 'sub_789' }), TALLY, edge.w.document.getElementById('other').contentWindow);
check('another submission from another iframe on the page is recorded', edge.submits().length === 2);

post(edge, submitted({ id: 'sub_000', fields: [{ id: 'h', title: 'ref', type: 'HIDDEN_FIELDS', answer: { value: 'x' } }] }),
     TALLY, tallyFrame);
check('a submission with no visible answers records nothing', edge.submits().length === 2);

console.log('\n# Page without a Tally embed');
const plain = makePage('https://www.getmaxim.ai/pricing', '<!doctype html><html><body><p>no iframe</p></body></html>');
post(plain, submitted(), TALLY, plain.w);
post(plain, submitted(), TALLY, null);
check('nothing recorded', plain.submits().length === 0);

console.log('\n' + (failures === 0 ? 'ALL PASSED' : failures + ' CHECK(S) FAILED'));
process.exit(failures === 0 ? 0 : 1);
