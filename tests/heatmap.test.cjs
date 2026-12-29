const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const script = html.match(/<script>([\s\S]+)<\/script>/)[1];

async function page(rows, {now='2026-12-01T00:15:00.000Z', header='', ok=true} = {}) {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {
      style: {}, textContent: '', innerHTML: '', handlers: {},
      addEventListener(type, callback) { this.handlers[type] = callback; }
    });
    return nodes.get(id);
  };
  const clock = new Date(now).valueOf();
  class FixedDate extends Date {
    constructor(...args) { super(...(args.length ? args : [clock])); }
    static now() { return clock; }
  }
  const requests = [];
  vm.runInNewContext(script, {
    Date: FixedDate, AbortController, setTimeout, clearTimeout,
    document: {getElementById: node},
    fetch: async (url, options) => {
      requests.push({url,options});
      return {ok, status: ok ? 200 : 429, headers: {get() {return header;}},
        json: async () => rows};
    },
    console,
  });
  await new Promise(resolve => setImmediate(resolve));
  return {nodes, node, requests};
}

const model = (name, createdAt) => ({id:'SZLHOLDINGS/' + name, createdAt, private:false});
test('UTC month boundary, including a December 1 release before local midnight', async () => {
  const {node} = await page([
    model('family-a-before', '2026-11-30T23:50:00Z'),
    model('family-a-after', '2026-12-01T00:10:00Z')
  ]);
  const rendered = node('heat').innerHTML;
  assert.match(rendered, /FAMILY-A 2026-11 1 release\(s\)/);
  assert.match(rendered, /FAMILY-A 2026-12 1 release\(s\)/);
  assert.equal(node('panel').style.display,'block');
});

test('unknown dates are explicitly accounted for, along with outside-window records', async () => {
  const {node} = await page([
    model('family-a-current', '2026-12-01T00:10:00Z'),
    model('family-b-old', '2020-01-02T00:00:00Z'),
    model('family-c-missing', undefined),
    model('family-d-invalid', '2026-11-31T00:00:00Z'),
    model('family-e-future', '2026-12-02T00:00:00Z'),
  ]);
  assert.match(node('stats').innerHTML, /<b>1<\/b> releases shown/);
  assert.match(node('stats').innerHTML, /<b>1<\/b> earlier releases/);
  assert.match(node('stats').innerHTML, /<b>3<\/b> unknown release dates/);
  assert.match(node('stats').innerHTML, /<b>5<\/b> public model records observed/);
});

test('malformed and duplicate records cannot be presented as a successful listing', async () => {
  const good = model('family-a-one','2026-12-01T00:10:00Z');
  for (const rows of [[good,{id:'not-org/example'}], [good,good], [{...good,private:true}], [{...good,id:good.id+'\n'}], [null], [{...good,modelId:'SZLHOLDINGS/other'}]]) {
    const {node} = await page(rows);
    assert.match(node('err').textContent, /^FAIL-CLOSED:/);
    assert.notEqual(node('panel').style.display,'block');
  }
});

test('offset timestamps map onto UTC month and month labels carry a year', async () => {
  const {node} = await page([
    model('family-a-offset','2026-12-01T02:10:00+02:00'),
    model('family-a-prior','2026-11-30T19:05:00-05:00')
  ]);
  assert.match(node('heat').innerHTML, /FAMILY-A 2026-12 2 release\(s\)/);
  assert.match(node('heat').innerHTML, />2025-07<\/th>/);
  assert.match(node('heat').innerHTML, /aria-label="FAMILY-A 2026-12 2 release\(s\)"/);
});

test('all observed records are accounted for, including a 25th family', async () => {
  const rows = Array.from({length:25}, (_,i) =>
    model('set'+i.toString().padStart(2,'0')+'-v1','2026-11-11T12:00:00Z'));
  const {node} = await page(rows);
  assert.match(node('stats').innerHTML, /<b>24<\/b> releases shown/);
  assert.match(node('stats').innerHTML, /<b>1<\/b> releases in other families/);
  assert.match(node('stats').innerHTML, /<b>25<\/b> public model records observed/);
  assert.doesNotMatch(node('heat').innerHTML, /SET24-V1/);
  assert.match(node('heat').innerHTML, /SET00-V1/);
});

test('a visible continuation, response cap, failure, or non-list causes an unavailable view', async () => {
  const record = model('family-a-one','2026-12-01T00:10:00Z');
  for (const [rows,opt] of [
    [[record],{header:'<https://huggingface.co/api/models?cursor=abc>; rel="next"'}],
    [Array(1000).fill(record),{}],
    [[record],{ok:false}],
    [{},{}],
  ]) {
    const {node} = await page(rows,opt);
    assert.match(node('err').textContent,/^FAIL-CLOSED:/);
    assert.equal(node('panel').style.display,'none');
  }
});

test('an empty public listing is displayed as a zero observation without fabricating cells', async () => {
  const {node,requests} = await page([]);
  assert.match(node('stats').innerHTML, /<b>0<\/b> public model records observed/);
  assert.match(node('heat').textContent, /No observed model records/);
  assert.equal(node('panel').style.display,'block');
  assert.equal(requests[0].options.credentials,'omit');
  assert.equal(requests[0].options.redirect,'error');
});

test('selected model information uses the time bin in the accessible button', async () => {
  const {node} = await page([
    model('family-a-one','2026-12-01T00:10:00Z'),
    model('family-a-two','2026-11-11T18:45:00Z')
  ]);
  node('heat').handlers.click({target:{closest() {return {dataset:{f:'FAMILY-A',k:'2026-12'}};}}});
  assert.match(node('detail').innerHTML,/https:\/\/huggingface\.co\/SZLHOLDINGS\/family-a-one/);
  assert.doesNotMatch(node('detail').innerHTML,/family-a-two/);
});

test('the page reflows on narrow screens and the heatmap scrolls in a labelled keyboard region', () => {
  assert.match(html, /<meta name="viewport" content="width=device-width, initial-scale=1"\/>/);
  const region = html.match(/<div id="heat"[^>]*>/)[0];
  assert.match(region, /tabindex="0"/);
  assert.match(region, /role="region"/);
  assert.match(region, /aria-label="[^"]+"/);
  const help = region.match(/aria-describedby="([^"]+)"/)[1];
  assert.ok(html.includes('id="' + help + '"'));
  assert.match(html, /#heat \{[^}]*max-width:100%;[^}]*overflow-x:auto;/);
  assert.match(html, /#heat:focus-visible \{[^}]*outline:2px/);
  assert.match(html, /button\.c \{ min-width:44px; min-height:44px; \}/);
  assert.match(html, /prefers-reduced-motion:reduce/);
});

test('a loading state is shown first and removed after success, an empty listing or failure', async () => {
  assert.match(html, /<p id="loading"[^>]*role="status">Loading/);
  const record = model('family-a-one','2026-12-01T00:10:00Z');
  for (const [rows,opt] of [[[record],{}], [[],{}], [[record],{ok:false}]]) {
    const {node} = await page(rows,opt);
    assert.equal(node('loading').style.display,'none');
  }
});

test('markup in a model identity is refused and never reaches the page', async () => {
  for (const name of ['<img src=x onerror=alert(1)>', 'a"onfocus="alert(1)', "a'b", 'a&lt;b']) {
    const {node} = await page([model(name,'2026-12-01T00:10:00Z')]);
    assert.match(node('err').textContent,/^FAIL-CLOSED:/);
    assert.equal(node('heat').innerHTML,'');
    assert.equal(node('stats').innerHTML,'');
  }
});
