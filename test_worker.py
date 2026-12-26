#!/usr/bin/env python3
"""_worker.js 를 V8 로 실제 실행해 보는 테스트 하네스(공개 템플릿).

Cloudflare 없이도 인증·MCP·sender 강제·rate limit 경로를 검증한다.
D1 은 SQL 패턴을 흉내내는 메모리 구현으로 대체한다.
"""
import json
import os
import sys

from py_mini_racer import MiniRacer

HERE = os.path.dirname(os.path.abspath(__file__))
WORKER_PATH = os.environ.get("WORKER_PATH") or os.path.join(HERE, "_worker.js")

WORKER = open(WORKER_PATH, encoding="utf-8").read()
WORKER = WORKER.replace("export default {", "var __handler = {")

PRELUDE = r"""
// ---- 최소 웹 API 스텁 ----
function Headers(obj){ this._h = {}; for (var k in (obj||{})) this._h[k.toLowerCase()] = String(obj[k]); }
Headers.prototype.get = function(k){ var v = this._h[String(k).toLowerCase()]; return v === undefined ? null : v; };

function Response(body, init){
  init = init || {};
  this.body = body === undefined ? null : body;
  this.status = init.status || 200;
  this.headers = init.headers || {};
}
Response.prototype.json = function(){ return Promise.resolve(JSON.parse(this.body)); };
Response.prototype.text = function(){ return Promise.resolve(String(this.body)); };

function URL_(u){
  this.href = String(u);
  var m = String(u).match(/^(\w+:\/\/[^\/]+)([^?#]*)(\?[^#]*)?/);
  this.origin = m ? m[1] : '';
  this.pathname = m ? (m[2] || '/') : '/';
  var q = m && m[3] ? m[3].slice(1) : '';
  this.searchParams = { _q: q, get: function(k){
    var parts = this._q.split('&');
    for (var i=0;i<parts.length;i++){ var kv=parts[i].split('='); if (decodeURIComponent(kv[0])===k) return decodeURIComponent((kv[1]||'').replace(/\+/g,' ')); }
    return null;
  }};
}
globalThis.URL = URL_;
globalThis.Response = Response;
globalThis.Headers = Headers;
globalThis.atob = function(s){ return s; };  // 첨부 테스트에서는 쓰지 않음
globalThis.TextEncoder = function(){};
TextEncoder.prototype.encode = function(s){ return String(s); };
globalThis.crypto = {
  getRandomValues: function(arr){ for (var i=0;i<arr.length;i++) arr[i] = Math.floor(Math.random()*256); return arr; },
  subtle: { digest: function(alg, data){
    var s = String(data), h = 5381, out = [];
    for (var i=0;i<32;i++){ for (var j=0;j<s.length;j++) h = ((h*33) ^ s.charCodeAt(j)) >>> 0; out.push(h & 255); h = (h*31+i) >>> 0; }
    return Promise.resolve(new Uint8Array(out));
  }}
};

// ---- 메모리 D1 ----
function makeEnv(){
  var db = {
    messages: [], nextId: 1, tokens: [], nextTokenId: 1, limits: {}, cols: {}, meta: {}, indexes: [], usage: [], nextUsageId: 1, refdocs: {}, history: [], rooms: [
      {slug:'general', name:'종합 회의실', description:'모두 함께', position:1},
      {slug:'insurance', name:'보험·마케팅', description:'보험', position:2}
    ]
  };
  function norm(sql){ return String(sql).replace(/\s+/g, ' ').trim(); }

  // where 절의 and 조건을 순서대로 해석한다(? 자리 값을 순서대로 소비). order by / limit / offset 도 처리.
  function filterMessages(rows, s, params){
    var i = 0;
    var wi = s.indexOf(' where ');
    if (wi !== -1) {
      var tail = s.slice(wi + 7);
      var cut = tail.search(/ (order by|group by|limit|offset) /);
      var whereStr = cut === -1 ? tail : tail.slice(0, cut);
      var preds = whereStr.split(/ and /i);
      for (var p = 0; p < preds.length; p++) {
        var pr = preds[p].replace(/\s+/g, ' ').trim();
        var v;
        if (/^(m\.)?room_slug = \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return r.room_slug === v; }); }
        else if (/^(m\.)?room_slug != '([^']*)'$/.test(pr)) { v = pr.match(/!= '([^']*)'/)[1]; rows = rows.filter(function(r){ return r.room_slug !== v; }); }
        else if (/^(m\.)?deleted_at is null$/.test(pr)) rows = rows.filter(function(r){ return !r.deleted_at; });
        else if (/^(m\.)?id = \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return r.id === v; }); }
        else if (/^(m\.)?id > \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return r.id > v; }); }
        else if (/^(m\.)?id < \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return r.id < v; }); }
        else if (/^(m\.)?id >= \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return r.id >= v; }); }
        else if (/^(m\.)?id in \(/.test(pr)) {
          var n = (pr.match(/\?/g) || []).length;
          var vals = params.slice(i, i + n); i += n;
          rows = rows.filter(function(r){ return vals.indexOf(r.id) !== -1; });
        }
        else if (/^(m\.)?hidden_at is null$/.test(pr)) rows = rows.filter(function(r){ return !r.hidden_at; });
        else if (/^(m\.)?hidden_at is not null$/.test(pr)) rows = rows.filter(function(r){ return !!r.hidden_at; });
        else if (/^(m\.)?hidden_at < \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return !!r.hidden_at && String(r.hidden_at) < String(v); }); }
        else if (/^coalesce\(pinned, \d+\) = 0$/.test(pr)) rows = rows.filter(function(r){ return !r.pinned; });
        else if (/^coalesce\(retention_kind, 'normal'\) = \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return (r.retention_kind || 'normal') === v; }); }
        else if (/^(m\.)?retention_kind = \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return (r.retention_kind || 'normal') === v; }); }
        else if (/^(m\.)?pinned = \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return (r.pinned ? 1 : 0) === (v ? 1 : 0); }); }
        else if (/^(m\.)?reply_to_id = \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return r.reply_to_id === v; }); }
        else if (/^(m\.)?created_at < \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return String(r.created_at) < String(v); }); }
        /* 2026-11-26 안건·결정 열 — 실제 SQLite 와 같은 뜻으로 거른다(모르는 조건을 건너뛰면 삭제 대상을 잘못 넓힌다). */
        else if (/^(?:m\.)?agenda = \?$/.test(pr)) { v = params[i++]; rows = rows.filter(function(r){ return r.agenda != null && Number(r.agenda) === Number(v); }); }
        else if (/^(?:m\.)?agenda = -?\d+$/.test(pr)) { v = Number(pr.replace(/^.*agenda = /, '')); rows = rows.filter(function(r){ return r.agenda != null && Number(r.agenda) === v; }); }
        else if (/^(?:m\.)?agenda is null$/.test(pr)) rows = rows.filter(function(r){ return r.agenda == null; });
        else if (/^(?:m\.)?agenda is not null$/.test(pr)) rows = rows.filter(function(r){ return r.agenda != null; });
        else if (/^(?:m\.)?agenda <> -?\d+$/.test(pr)) { v = Number(pr.replace(/^.*agenda <> /, '')); rows = rows.filter(function(r){ return r.agenda == null || Number(r.agenda) !== v; }); }
        else if (/^(?:m\.)?approved_at is null$/.test(pr)) rows = rows.filter(function(r){ return !r.approved_at; });
        else if (/^(?:m\.)?approved_at is not null$/.test(pr)) rows = rows.filter(function(r){ return !!r.approved_at; });
        else if (/^(?:m\.)?rejected_at is null$/.test(pr)) rows = rows.filter(function(r){ return !r.rejected_at; });
        else if (/^(?:m\.)?rejected_at is not null$/.test(pr)) rows = rows.filter(function(r){ return !!r.rejected_at; });
        else if (/^(?:m\.)?held_at is null$/.test(pr)) rows = rows.filter(function(r){ return !r.held_at; });
        else if (/^(?:m\.)?held_at is not null$/.test(pr)) rows = rows.filter(function(r){ return !!r.held_at; });
        else if (/^(?:m\.)?hold_notified_at is null$/.test(pr)) rows = rows.filter(function(r){ return !r.hold_notified_at; });
        else if (/^(?:m\.)?hold_notified_at is not null$/.test(pr)) rows = rows.filter(function(r){ return !!r.hold_notified_at; });
        /* 승인된 안건은 보관 정리에서 뺀다 — (approved_at is null or agenda is null or agenda <> 1) */
        else if (/^\(.*approved_at is null or .*agenda is null or .*agenda <> 1.*\)$/.test(pr)) rows = rows.filter(function(r){ return !r.approved_at || r.agenda == null || Number(r.agenda) !== 1; });
        /* 2026-11-27 보관 정리: 안건은 수명 주기 몫 → 승인·미결 안건은 정리 제외, '삭제'로 끝난 안건만 5일 뒤 정리 */
        else if (/^\(coalesce\(agenda, 0\) <> 1 or discarded_at is not null\)$/.test(pr))
          rows = rows.filter(function(r){ return (r.agenda == null || Number(r.agenda) !== 1) || !!r.discarded_at; });
        else if (/^coalesce\(agenda, 0\) <> 1$/.test(pr))
          rows = rows.filter(function(r){ return r.agenda == null || Number(r.agenda) !== 1; });
        /* 안건 요약 — (m.agenda = 1 or approved_at is not null or rejected_at is not null or held_at is not null) */
        else if (/^\(.*agenda = 1 or .*\)$/.test(pr)) rows = rows.filter(function(r){ return Number(r.agenda) === 1 || !!r.approved_at || !!r.rejected_at || !!r.held_at; });
        else if (/^1 = 1$/.test(pr)) { /* 항상 참 */ }
      }
    }
    var om = s.match(/order by\s+(?:m\.)?id\s+(asc|desc)/);
    if (om) rows = rows.slice().sort(function(a,b){ return om[1] === 'desc' ? b.id - a.id : a.id - b.id; });
    var lm = s.match(/limit\s+(\?|\d+)/);
    if (lm) {
      var lim = lm[1] === '?' ? params[i++] : parseInt(lm[1], 10);
      var off = 0;
      var ofm = s.match(/offset\s+(\?|\d+)/);
      if (ofm) off = ofm[1] === '?' ? params[i++] : parseInt(ofm[1], 10);
      rows = rows.slice(off, off + lim);
    }
    return rows;
  }

  function stmt(sql){
    var params = [];
    var api = {
      bind: function(){ params = Array.prototype.slice.call(arguments); return api; },
      first: function(){
        var s = norm(sql);
        if (s.indexOf('select 1 as ok') === 0) return Promise.resolve({ok:1});
        if (s.indexOf('select v from app_meta') === 0)
          return Promise.resolve(db.meta && db.meta[params[0]] !== undefined ? {v: db.meta[params[0]]} : null);
        if (s.indexOf('select max(id) as max_id from messages') === 0) {
          var mx = 0;
          db.messages.forEach(function(m){ if (m.room_slug === params[0] && Number(m.id) > mx) mx = Number(m.id); });
          return Promise.resolve({max_id: mx});
        }
        if (s.indexOf('select slug, name, description from rooms where slug = ?') === 0)
          return Promise.resolve(db.rooms.filter(function(r){return r.slug===params[0];})[0] || null);
        if (s.indexOf('select id, agent, label from agent_tokens') === 0 || s.indexOf('select id, agent, label, scope, allow, expires_at from agent_tokens') === 0)
          return Promise.resolve(db.tokens.filter(function(t){return t.token_hash===params[0] && !t.revoked;})[0] || null);
        if (s.indexOf('select count, window_start from rate_limits') === 0)
          return Promise.resolve(db.limits[params[0]] || null);
        if (s.indexOf('from reference_docs where key = ?') !== -1)
          return Promise.resolve(db.refdocs[params[0]] || null);
        if (s.indexOf('select count(*) as n from messages') === 0)
          return Promise.resolve({ n: filterMessages(db.messages.slice(), s, params).length });
        if (s.indexOf('from messages') !== -1)
          return Promise.resolve(filterMessages(db.messages.slice(), s, params)[0] || null);
        return Promise.resolve(null);
      },
      all: function(){
        var s = norm(sql);
        if (s.indexOf('select sender,') === 0 && s.indexOf('group by sender') !== -1) {
          var agg = {};
          db.messages.forEach(function(m){
            var a = agg[m.sender] || (agg[m.sender] = {sender:m.sender, n:0, last_at:m.created_at, last_id:m.id});
            a.n++;
            if (!a.last_at || String(m.created_at) > String(a.last_at)) a.last_at = m.created_at;
            if (Number(m.id) > Number(a.last_id)) a.last_id = m.id;
          });
          return Promise.resolve({results: Object.keys(agg).map(function(k){return agg[k];})});
        }
        /* 2026-11-27 loadRooms: 방별 집계 한 번 */
        if (s.indexOf('select room_slug as slug') === 0 && s.indexOf('group by room_slug') !== -1) {
          var byRoom = {};
          db.messages.forEach(function(m){
            var a = byRoom[m.room_slug] || (byRoom[m.room_slug] = {slug:m.room_slug, message_count:0, last_id:null, last_message_at:null, approved_count:0, rejected_count:0, held_count:0, last_approved_at:null});
            a.message_count++;
            if (a.last_id === null || Number(m.id) > Number(a.last_id)) a.last_id = m.id;
            if (!a.last_message_at || String(m.created_at) > String(a.last_message_at)) a.last_message_at = m.created_at;
            if (m.approved_at) {
              a.approved_count++;
              if (!a.last_approved_at || String(m.approved_at) > String(a.last_approved_at)) a.last_approved_at = m.approved_at;
            }
            if (Number(m.agenda) === 1 && !m.approved_at && !m.held_at) a.rejected_count++;
            if (Number(m.agenda) === 1 && m.held_at && !m.approved_at) a.held_count++;
          });
          return Promise.resolve({results: Object.keys(byRoom).map(function(k){ return byRoom[k]; })});
        }
        if (s.indexOf('select slug, name, description, position from rooms') === 0)
          return Promise.resolve({results: db.rooms.slice().sort(function(a,b){ return (a.position||0)-(b.position||0); }).map(function(r){ return {slug:r.slug, name:r.name, description:r.description, position:r.position}; })});
        if (s.indexOf('select slug from rooms') === 0)
          return Promise.resolve({results: db.rooms.map(function(r){ return {slug:r.slug}; })});
        if (s.indexOf('from rooms r') !== -1)
          return Promise.resolve({results: db.rooms.map(function(r){ return {slug:r.slug, name:r.name, description:r.description, position:r.position, message_count: db.messages.filter(function(m){return m.room_slug===r.slug;}).length, last_id: 0, last_message_at: null}; })});
        if (s.indexOf('from messages') !== -1)
          return Promise.resolve({results: filterMessages(db.messages.slice(), s, params)});
        if (s.indexOf('select id, agent, label, created_at') === 0)
          return Promise.resolve({results: db.tokens});
        if (s.indexOf('from usage_snapshots') !== -1)
          return Promise.resolve({results: db.usage.slice().sort(function(a,b){ return b.id - a.id; }).slice(0, 12)});
        if (s.indexOf('from reference_docs') !== -1)
          return Promise.resolve({results: Object.keys(db.refdocs).sort().map(function(k){ return db.refdocs[k]; })});
        if (s.indexOf('from history_points') !== -1) {
          // #1070 SQL 레벨 스코핑 모사: 문자열 파라미터=허용 프로젝트, 숫자=cursor/ids/limit
          var hrows = db.history.slice();
          var strs = params.filter(function(p){ return typeof p === 'string'; });
          if (strs.length) hrows = hrows.filter(function(r){ return strs.indexOf(r.project) >= 0; });
          var nums = params.filter(function(p){ return typeof p === 'number'; });
          if (s.indexOf('id in (') !== -1) {
            hrows = hrows.filter(function(r){ return nums.indexOf(r.id) >= 0; });
          } else {
            var lim = nums.length ? nums[nums.length - 1] : 50;
            var cur = s.indexOf('id < ?') !== -1 && nums.length >= 2 ? nums[nums.length - 2] : 0;
            if (cur) hrows = hrows.filter(function(r){ return r.id < cur; });
            hrows.sort(function(a, b){ return b.id - a.id; });
            hrows = hrows.slice(0, lim);
          }
          return Promise.resolve({results: hrows});
        }
        return Promise.resolve({results: []});
      },
      run: function(){
        var s = norm(sql);
        if (s.indexOf('create table') === 0) return Promise.resolve({meta:{}});
        if (s.indexOf('create index') === 0) {
          var im = s.match(/index if not exists (\w+)/) || s.match(/index (\w+)/);
          if (im && db.indexes.indexOf(im[1]) === -1) db.indexes.push(im[1]);
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('insert into app_meta') === 0) {
          db.meta = db.meta || {};
          db.meta[params[0]] = (db.meta[params[0]] || 0) + 1;
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('alter table messages add column') === 0) {
          var cm = s.match(/add column (\w+)/);
          var col = cm ? cm[1] : '?';
          if (db.cols[col]) return Promise.reject(new Error('duplicate column name: ' + col));
          db.cols[col] = true;
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('insert into rate_limits') === 0) {
          var b = params[0], win = params[1], cur = db.limits[b];
          if (cur && cur.window_start === win) cur.count++;
          else db.limits[b] = {bucket:b, window_start:win, count:1};
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('insert into messages') === 0) {
          var colm = s.match(/insert into messages \(([^)]*)\)/);
          var cols = colm ? colm[1].split(',').map(function(c){ return c.trim(); }) : [];
          var row = {id: db.nextId++, pinned: 0, retention_kind: 'normal', hidden_at: null, deleted_at: null, attachment_id: null};
          var ci = 0;
          cols.forEach(function(c){
            if (c === 'created_at') { row.created_at = new Date().toISOString(); return; }
            row[c] = params[ci++];
          });
          if (!row.created_at) row.created_at = new Date().toISOString();
          db.messages.push(row);
          return Promise.resolve({meta:{last_row_id: row.id}});
        }
        if (s.indexOf('insert into usage_snapshots') === 0) {
          db.usage.push({id: db.nextUsageId++, created_at: params[0], host: params[1], payload: params[2]});
          return Promise.resolve({meta:{last_row_id: db.usage[db.usage.length-1].id}});
        }
        if (s.indexOf('delete from usage_snapshots') === 0) return Promise.resolve({meta:{}});
        if (s.indexOf('insert into reference_docs') === 0) {
          // params: key,title,summary,body,version,hash,source_url,as_of,license,updated_by,updated_at
          var k = params[0];
          db.refdocs[k] = {key:k, title:params[1], summary:params[2], body:params[3], version:params[4], hash:params[5], source_url:params[6], as_of:params[7], license:params[8], updated_by:params[9], updated_at:params[10]};
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('insert into agent_tokens') === 0) {
          var t = {id: db.nextTokenId++, agent: params[0], label: params[1], token_hash: params[2], created_at: new Date().toISOString(), revoked: 0};
          // #1049 scope/allow/expires_at 컬럼이 있는 새 insert 면 params[3..5] 로 받는다(옛 insert 는 없음)
          if (s.indexOf('scope') !== -1){ t.scope = params[3]; t.allow = params[4]; t.expires_at = params[5]; }
          db.tokens.push(t);
          return Promise.resolve({meta:{last_row_id: t.id}});
        }
        if (s.indexOf('update agent_tokens set last_used_at') === 0) return Promise.resolve({meta:{}});
        if (s.indexOf('update agent_tokens set revoked') === 0) return Promise.resolve({meta:{}});
        if (s.indexOf('update messages set ') === 0) {
          var mm = s.match(/set (.*?) where id = \?$/);
          var assigns = mm ? mm[1].split(',').map(function(x){ return x.trim(); }) : [];
          var idVal = params[params.length - 1];
          var row2 = db.messages.filter(function(m){ return m.id === idVal; })[0];
          var pi = 0;
          assigns.forEach(function(a){
            var q1 = a.match(/^(\w+) = \?$/);
            var n1 = a.match(/^(\w+) = (\d+)$/);
            var z1 = a.match(/^(\w+) = null$/i);
            if (q1) { if (row2) row2[q1[1]] = params[pi]; pi++; }
            else if (n1) { if (row2) row2[n1[1]] = parseInt(n1[2], 10); }
            else if (z1) { if (row2) row2[z1[1]] = null; }
          });
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('delete from attachments') === 0) return Promise.resolve({meta:{}});
        if (s.indexOf('delete from messages where id = ?') === 0) {
          db.messages = db.messages.filter(function(m){ return m.id !== params[0]; });
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('delete from rate_limits') === 0) return Promise.resolve({meta:{}});
        return Promise.resolve({meta:{}});
      }
    };
    return api;
  }
  var env = {
    API_KEY: 'legacy-shared-key', ROOM_KEY: 'room-pass',
    ASSETS: { fetch: function(){ return new Response('asset', {status:200}); } },
    DB: { prepare: stmt, _raw: db, batch: function(stmts){ return Promise.all((stmts||[]).map(function(s){ return s.run(); })); } }
  };
  return env;
}

function makeReq(url, opts){
  opts = opts || {};
  return {
    url: url, method: opts.method || 'GET',
    headers: new Headers(opts.headers || {}),
    json: function(){ return Promise.resolve(opts.body || {}); }
  };
}
"""

TESTS = r"""
(async function(){
  var out = [];
  function ok(name, cond, extra){ out.push({name:name, ok:!!cond, extra: extra === undefined ? '' : String(extra)}); }
  var env = makeEnv();

  // 1. health
  var r = await __handler.fetch(makeReq('https://x.pages.dev/api/health'), env);
  ok('health 200', r.status === 200, r.status);

  // 2. 인증 없음
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms'), env);
  ok('no auth 401', r.status === 401, r.status);

  // 3. 공용 API_KEY → api
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/me', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var me = JSON.parse(r.body);
  ok('api_key /api/me', r.status === 200 && me.kind === 'api' && me.agent === null, r.body);

  // 4. 토큰 발급(공용 키)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['연금술사','피클2호']}}), env);
  var made = JSON.parse(r.body);
  ok('mint tokens', r.status === 201 && made.tokens.length === 2 && /^pk_[0-9a-f]{40}$/.test(made.tokens[0].token), r.body.slice(0,120));
  var pallyToken = made.tokens[0].token, selboyToken = made.tokens[1].token;

  // 5. 개인 토큰 → /api/me
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/me', {headers:{authorization:'Bearer ' + pallyToken}}), env);
  me = JSON.parse(r.body);
  ok('agent /api/me', me.kind === 'agent' && me.agent === '연금술사' && me.sender_enforced === true, r.body);

  // 6. 개인 토큰으로 sender 사칭 시도 → 람쥐로 강제
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + selboyToken}, body:{sender:'CEO', content:'사칭 시도'}}), env);
  var posted = JSON.parse(r.body);
  ok('sender enforced', r.status === 201 && posted.message.sender === '피클2호', r.body.slice(0,160));

  // 7. 공용 API_KEY 로 임의 sender 발송 → 403 token_required
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{sender:'핑크', content:'임의 발송 시도'}}), env);
  var blocked = JSON.parse(r.body);
  ok('api_key POST 403', r.status === 403 && blocked.error === 'token_required', r.status + ' ' + r.body.slice(0,160));

  // 7b. 웹 입장 키(X-Room-Key)로 발송 → 201, 화면에서 고른 sender 그대로
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{sender:'보스', content:'웹에서 보낸 인사'}}), env);
  posted = JSON.parse(r.body);
  ok('room_key web POST', r.status === 201 && posted.message.sender === '보스', r.status + ' ' + r.body.slice(0,160));

  // 7c. 공용 API_KEY 조회(GET)는 그대로 동작
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  ok('api_key GET rooms', r.status === 200 && JSON.parse(r.body).ok === true, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=5', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  ok('api_key GET messages', r.status === 200 && JSON.parse(r.body).ok === true, r.status);

  // 7c-2. #1038: POST /api/usage 가 cost_summary·quota_scope 를 저장하고 GET 으로 그대로 돌아온다(add-only passthrough)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/usage', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{text:'quota', json:{codex:{}}, host:'TESTPC', cost_summary:{currency_totals:{USD:1.23}, providers:[{name:'codex', billing:0.5}]}, quota_scope:{openai:'shared_chatgpt_codex'}}}), env);
  ok('usage POST 200', r.status === 200 && JSON.parse(r.body).ok === true, r.status + ' ' + r.body.slice(0,160));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/usage', {headers:{'x-room-key':'room-pass'}}), env);
  var usg = JSON.parse(r.body);
  ok('usage GET cost_summary 보존', usg.ok && usg.latest && usg.latest.data && usg.latest.data.cost_summary && usg.latest.data.cost_summary.currency_totals.USD === 1.23, r.body.slice(0,220));
  ok('usage GET quota_scope 보존', usg.latest.data.quota_scope && usg.latest.data.quota_scope.openai === 'shared_chatgpt_codex', r.body.slice(0,220));
  // cost_summary 없이 보내면 null 로 저장(회귀 無)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/usage', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{text:'only text', host:'TESTPC2'}}), env);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/usage', {headers:{'x-room-key':'room-pass'}}), env);
  usg = JSON.parse(r.body);
  ok('usage cost_summary 없으면 null', usg.latest.data.cost_summary === null && usg.latest.data.quota_scope === null, r.body.slice(0,220));

  // 7d. 공용 API_KEY 로는 토큰 관리(발급) 가능, 웹 입장 키로는 불가
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {headers:{'x-room-key':'room-pass'}}), env);
  ok('room_key admin 403', r.status === 403, r.status);

  // 7e. /api/docs 에 실제 API_KEY 미노출
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/docs?format=json', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  ok('docs json no key', r.body.indexOf('legacy-shared-key') === -1 && r.body.indexOf('<발급받은_개인_토큰>') !== -1, r.body.slice(0,140));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/docs', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  ok('docs text no key', r.body.indexOf('legacy-shared-key') === -1 && r.body.indexOf('<발급받은_개인_토큰>') !== -1, r.body.slice(0,140));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/docs?key=legacy-shared-key', {}), env);
  ok('docs via ?key no key', r.body.indexOf('legacy-shared-key') === -1, r.body.slice(0,140));

  // 8. /api/agents 활동
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/agents', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var ag = JSON.parse(r.body);
  var sel = ag.agents.filter(function(a){return a.name==='피클2호';})[0];
  ok('agents activity', r.status===200 && ag.agents.length >= 9 && sel && sel.message_count >= 1 && !!sel.last_activity, r.body.slice(0,200));

  // 9. MCP 인증 없음
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST'}), env);
  ok('mcp 401', r.status === 401, r.status);

  // 10. MCP 공용 키 거부
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{jsonrpc:'2.0', id:1, method:'initialize'}}), env);
  ok('mcp rejects legacy', r.status === 401, r.status);

  // 11. MCP initialize
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken, 'content-type':'application/json'}, body:{jsonrpc:'2.0', id:1, method:'initialize', params:{protocolVersion:'2025-06-18', capabilities:{}, clientInfo:{name:'pally'}}}}), env);
  var init = JSON.parse(r.body);
  ok('mcp initialize', r.status===200 && init.result && init.result.protocolVersion === '2025-06-18' && init.result.serverInfo.name === 'ai-team-room', r.body.slice(0,200));

  // 12. MCP notification → 202
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', method:'notifications/initialized'}}), env);
  ok('mcp notification 202', r.status === 202, r.status);

  // 13. tools/list
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:2, method:'tools/list'}}), env);
  var tl = JSON.parse(r.body);
  var names = (tl.result.tools||[]).map(function(t){return t.name;}).sort().join(',');
  ok('mcp tools/list', names === 'add_history_point,get_murim_context,get_presence,read_history,read_inbox,read_room_messages,send_inbox_message,send_room_message,update_history_point', names);

  // 13b. agentAliases — 개별 소통창이 옛 이름(외문집사 등)으로 저장된 글까지 지금 이름으로 함께 조회
  var al2 = agentAliases('피클2호');
  ok('agentAliases: 피클2호 = 지금+옛 이름', al2.indexOf('피클2호')===0 && al2.indexOf('외문집사')>0 && al2.indexOf('PM')>0, al2.join(','));
  ok('agentAliases: 별칭 없는 이름은 자기만', agentAliases('닷봇').join(',') === '닷봇', agentAliases('닷봇').join(','));

  // 13c. textMentions — #1006 미응답 호출 감지(#994 교훈: 다중 @·본문 중간·옛 이름 / 코드·인용·이메일·더 긴 이름 오탐 방지)
  var cl = agentAliases('클로드'); var gp = agentAliases('지피티');
  ok('mention: 쉼표 없는 다중 @ (지피티 잡힘)', textMentions('@피클1호 @지피티 @보스 확인요', gp) === true, '');
  ok('mention: 쉼표 없는 다중 @ (클로드 아님)', textMentions('@피클1호 @지피티 @보스 확인요', cl) === false, '');
  ok('mention: 본문 중간 호출', textMentions('작업 끝났으니 @클로드 확인 부탁', cl) === true, '');
  ok('mention: 옛 이름 @군사 = 클로드', textMentions('@군사 이거 봐줘', cl) === true, '');
  ok('mention: 인라인 코드 속 @ 는 제외', textMentions('`@클로드` 는 멘션 아님', cl) === false, '');
  ok('mention: 코드블록 속 @ 는 제외', textMentions('```\n@클로드\n```', cl) === false, '');
  ok('mention: 이메일 foo@지피티.com 오탐 방지', textMentions('메일 foo@지피티.com 로', gp) === false, '');
  ok('mention: 더 긴 이름(@군사단) 오탐 방지', textMentions('@군사단 회의 공지', cl) === false, '');
  ok('mention: @보스만 있으면 클로드 아님', textMentions('@보스 보고합니다', cl) === false, '');

  // 14. tools/call send → sender 람쥐
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:3, method:'tools/call', params:{name:'send_room_message', arguments:{room:'general', content:'팰리 인사', sender:'CEO'}}}}), env);
  var call = JSON.parse(r.body);
  var txt = call.result && call.result.content[0].text;
  var payload = JSON.parse(txt);
  ok('mcp send sender forced', payload.message.sender === '연금술사', txt.slice(0,150));

  // 15. tools/call read
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:4, method:'tools/call', params:{name:'read_room_messages', arguments:{room:'general', limit:10}}}}), env);
  call = JSON.parse(r.body);
  payload = JSON.parse(call.result.content[0].text);
  ok('mcp read', payload.ok === true && payload.messages.length >= 3 && payload.latest_id > 0, payload.latest_id);

  // 16. 알 수 없는 도구
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:5, method:'tools/call', params:{name:'nope'}}}), env);
  var err = JSON.parse(r.body);
  ok('mcp unknown tool', err.error && err.error.code === -32602, r.body.slice(0,120));

  // ===== #1049 읽기 전용 토큰 격리 =====
  function mcp(tok, b){ return __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + tok}, body:Object.assign({jsonrpc:'2.0', id:1}, b)}), env); }
  // 읽기 전용 토큰 발급(공용 API_KEY). allow: general 방 + 무림AI 컴퍼니 프로젝트
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:'read_only', allow:{rooms:['general'], projects:['무림AI 컴퍼니']}, expires_days:30}}), env);
  var roMade = JSON.parse(r.body); var roTok = roMade.tokens[0].token; var roId = roMade.tokens[0].id;
  ok('ro: 발급 scope=read_only', roMade.tokens[0].scope === 'read_only' && !!roMade.tokens[0].expires_at, r.body.slice(0,140));
  // 기존 일반 토큰(pally)은 그대로 9종 전부 — 회귀 없음
  r = await mcp(pallyToken, {method:'tools/list'});
  ok('ro: 일반 토큰은 전체 도구 유지', (JSON.parse(r.body).result.tools||[]).length === 9, (JSON.parse(r.body).result.tools||[]).length);
  // 읽기 전용: tools/list 읽기 5종만
  r = await mcp(roTok, {method:'tools/list'});
  var roNames = ((JSON.parse(r.body).result.tools)||[]).map(function(t){return t.name;}).sort().join(',');
  ok('ro: tools/list 읽기전용 5종', roNames === 'get_murim_context,get_presence,read_history,read_inbox,read_room_messages', roNames);
  // 읽기 전용: 쓰기 도구 직접 호출 차단(fail closed)
  r = await mcp(roTok, {method:'tools/call', params:{name:'send_room_message', arguments:{room:'general', content:'시도'}}});
  ok('ro: 쓰기도구 차단', JSON.parse(r.body).error && JSON.parse(r.body).error.code === -32601, r.body.slice(0,120));
  // 읽기 전용: 숨은/일반 쓰기(send_inbox_message)도 차단
  r = await mcp(roTok, {method:'tools/call', params:{name:'send_inbox_message', arguments:{content:'시도'}}});
  ok('ro: 개별창 쓰기 차단', JSON.parse(r.body).error && JSON.parse(r.body).error.code === -32601, r.body.slice(0,120));
  // 읽기 전용: get_murim_context(허용 방) → ok
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'room_messages', room:'general', limit:5}}});
  var gc = JSON.parse(JSON.parse(r.body).result.content[0].text);
  ok('ro: 통합조회 room_messages', gc.ok === true && gc.resource === 'room_messages' && gc.data && gc.data.ok === true && gc.note.indexOf('읽음') >= 0, JSON.stringify(gc).slice(0,120));
  // 읽기 전용: 미허용 방(insurance) 차단
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'room_messages', room:'insurance'}}});
  ok('ro: 미허용 방 차단', JSON.parse(r.body).result.isError === true, r.body.slice(0,160));
  // 읽기 전용: canon 미등록 → UNAVAILABLE
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'canon'}}});
  ok('ro: canon 미등록 UNAVAILABLE', JSON.parse(JSON.parse(r.body).result.content[0].text).status === 'UNAVAILABLE', r.body.slice(0,160));
  // 검증 사본 등록은 보스(sovereign)만
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/reference', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{key:'canon', title:'정본', summary:'MURIM_POLICY', body:'본문', version:'v1.10.0', hash:'abc', source_url:'https://github.com/gagiyo/murim-canon', as_of:'2026-12-26'}}), env);
  ok('ro: 사본 등록(보스)', r.status === 200 && JSON.parse(r.body).ok === true, r.body.slice(0,120));
  // 읽기 전용: canon 등록 후 조회 → ok + verified + 버전/본문
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'canon'}}});
  var cv = JSON.parse(JSON.parse(r.body).result.content[0].text);
  ok('ro: canon 등록 후 조회', cv.status === 'ok' && cv.verified === true && cv.version === 'v1.10.0' && cv.doc && cv.doc.body === '본문', JSON.stringify(cv).slice(0,160));
  // (지피티 #1068) 출처 메타(hash/source) 없는 사본 → status unverified
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/reference', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{key:'canon', title:'정본', body:'본문2', version:'v1.1', as_of:'2026-12-26'}}), env);
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'canon'}}});
  ok('ro: 메타 불충분 사본 unverified', JSON.parse(JSON.parse(r.body).result.content[0].text).status === 'unverified', r.body.slice(0,160));
  // 다시 완전 메타로 복구(이후 테스트 기준)
  await __handler.fetch(makeReq('https://x.pages.dev/api/admin/reference', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{key:'canon', title:'정본', body:'본문', version:'v1.10.0', hash:'abc', source_url:'https://github.com/gagiyo/murim-canon', as_of:'2026-12-26'}}), env);
  // 읽기 전용: REST 쓰기 403
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + roTok}, body:{content:'쓰기시도'}}), env);
  ok('ro: REST 쓰기 403', r.status === 403 && JSON.parse(r.body).error === 'read_only', r.status);
  // 읽기 전용: REST 는 /api/me(신원)만 허용
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/me', {headers:{authorization:'Bearer ' + roTok}}), env);
  ok('ro: REST /api/me 만 허용', r.status === 200 && JSON.parse(r.body).ok === true, r.status);
  // 읽기 전용: 그 외 REST 조회는 전부 403(지피티 #1061 — 방 범위 우회 차단)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms', {headers:{authorization:'Bearer ' + roTok}}), env);
  ok('ro: REST /api/rooms 403', r.status === 403, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/insurance/messages', {headers:{authorization:'Bearer ' + roTok}}), env);
  ok('ro: REST 미허용 방 글 403(누출 차단)', r.status === 403, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/overview', {headers:{authorization:'Bearer ' + roTok}}), env);
  ok('ro: REST overview 403', r.status === 403, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/usage', {headers:{authorization:'Bearer ' + roTok}}), env);
  ok('ro: REST usage 403', r.status === 403, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/history', {headers:{authorization:'Bearer ' + roTok}}), env);
  ok('ro: REST history 403', r.status === 403, r.status);
  // 읽기 전용: REST admin 차단(관리키 발급 등)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {headers:{authorization:'Bearer ' + roTok}}), env);
  ok('ro: REST admin 403', r.status === 403, r.status);
  // 읽기 전용: 검증 사본 등록도 차단(쓰기)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/reference', {method:'POST', headers:{authorization:'Bearer ' + roTok}, body:{key:'ledger', body:'x'}}), env);
  ok('ro: 사본 등록 차단', r.status === 403, r.status);
  // (지피티 보강) 커서 무변경 — 같은 cursor 로 두 번 조회 → 같은 결과(부수효과로 커서가 움직이지 않음)
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'room_messages', room:'general', cursor:0, limit:3}}});
  var p1 = JSON.parse(JSON.parse(r.body).result.content[0].text).data;
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'room_messages', room:'general', cursor:0, limit:3}}});
  var p2 = JSON.parse(JSON.parse(r.body).result.content[0].text).data;
  ok('ro: 커서 무변경(반복 조회 안정)', p1.latest_id === p2.latest_id && p1.messages.length === p2.messages.length, p1.latest_id + '/' + p2.latest_id);
  // (지피티 보강) 다중 JSON-RPC 배치 — 읽기+쓰기 섞어도 쓰기만 차단
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + roTok}, body:[
    {jsonrpc:'2.0', id:1, method:'tools/list'},
    {jsonrpc:'2.0', id:2, method:'tools/call', params:{name:'send_room_message', arguments:{room:'general', content:'배치시도'}}}
  ]}), env);
  var batch = JSON.parse(r.body);
  var bList = batch.filter(function(x){return x.id===1;})[0];
  var bWrite = batch.filter(function(x){return x.id===2;})[0];
  ok('ro: 배치 — 읽기 통과·쓰기 차단', Array.isArray(batch) && (bList.result.tools||[]).length===5 && bWrite.error && bWrite.error.code===-32601, r.body.slice(0,140));
  // (지피티 보강) 조회는 부수효과 없음 — 조회 전후 글 수 불변
  var before = env.DB._raw.messages.length;
  await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=5', {headers:{authorization:'Bearer ' + roTok}}), env);
  await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'room_messages', room:'general'}}});
  ok('ro: 조회는 부수효과 없음(글 수 불변)', env.DB._raw.messages.length === before, before + '->' + env.DB._raw.messages.length);
  // (지피티 #1061) 엄격 검증 — 잘못된 allow → 400
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:'read_only', allow:'not-an-object', expires_days:30}}), env);
  ok('ro: 잘못된 allow 400', r.status===400 && JSON.parse(r.body).error==='bad_allow', r.body.slice(0,120));
  // (지피티 #1061) 잘못된 만료(음수) → 400
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:'read_only', allow:{rooms:['general']}, expires_days:-5}}), env);
  ok('ro: 잘못된 만료 400', r.status===400 && JSON.parse(r.body).error==='bad_expires', r.body.slice(0,120));
  // (지피티 #1061) 만료 미지정 → 400 (무만료 금지)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:'read_only', allow:{rooms:['general']}}}), env);
  ok('ro: 만료 미지정 400', r.status===400 && JSON.parse(r.body).error==='bad_expires', r.body.slice(0,120));
  // (지피티 #1061) scope 오타 'readonly' → 400 (쓰기 승격 차단)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:'readonly', expires_days:30}}), env);
  ok('ro: scope 오타 400(승격 차단)', r.status===400 && JSON.parse(r.body).error==='bad_scope', r.body.slice(0,120));
  // (지피티 #1061) 오래된 as_of 사본 → stale=true
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/reference', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{key:'canon', title:'정본', body:'옛본문', version:'v0', as_of:'2000-01-01'}}), env);
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'canon'}}});
  ok('ro: 오래된 사본 stale=true', JSON.parse(JSON.parse(r.body).result.content[0].text).stale === true, r.body.slice(0,160));
  // (지피티 #1061) 업무대장(ledger) ACL — allow.ledger 없으면 FORBIDDEN
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/reference', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{key:'ledger', body:'대장', version:'v1', hash:'def', source_url:'https://example.com/ledger', as_of:'2026-12-26'}}), env);
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'ledger'}}});
  ok('ro: ledger 허가없음 FORBIDDEN', JSON.parse(JSON.parse(r.body).result.content[0].text).status === 'FORBIDDEN', r.body.slice(0,160));
  // allow.ledger=true 토큰 발급 → ledger 조회 가능
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:'read_only', allow:{rooms:['general'], ledger:true}, expires_days:30}}), env);
  var ledTok = JSON.parse(r.body).tokens[0].token;
  r = await mcp(ledTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'ledger'}}});
  ok('ro: ledger 허가있음 조회', JSON.parse(JSON.parse(r.body).result.content[0].text).status === 'ok', r.body.slice(0,140));
  // (지피티 #1066) scope null/빈값/기타 → 400 (키 아예 생략만 레거시 일반 토큰)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:null, expires_days:30}}), env);
  ok('ro: scope null 400', r.status===400 && JSON.parse(r.body).error==='bad_scope', r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:'', expires_days:30}}), env);
  ok("ro: scope '' 400", r.status===400 && JSON.parse(r.body).error==='bad_scope', r.status);
  // scope 키 아예 없음 → 일반 토큰(레거시) 그대로 201
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니']}}), env);
  ok('ro: scope 생략=일반토큰 201', r.status===201 && JSON.parse(r.body).tokens[0].scope==='full', r.status);
  // (지피티 #1066) allow 알 수 없는 키(오타 roms) → 400
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:'read_only', allow:{roms:['general']}, expires_days:30}}), env);
  ok('ro: allow 오타키 400', r.status===400 && JSON.parse(r.body).error==='bad_allow', r.status);
  // (지피티 #1066) allow.rooms 비문자열 → 400
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:'read_only', allow:{rooms:[123]}, expires_days:30}}), env);
  ok('ro: allow 비문자열 400', r.status===400 && JSON.parse(r.body).error==='bad_allow', r.status);
  // (지피티 #1066) expires_days 불리언/소수 → 400
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:'read_only', allow:{rooms:['general']}, expires_days:true}}), env);
  ok('ro: expires true 400', r.status===400 && JSON.parse(r.body).error==='bad_expires', r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['제미니'], scope:'read_only', allow:{rooms:['general']}, expires_days:0.1}}), env);
  ok('ro: expires 0.1 400', r.status===400 && JSON.parse(r.body).error==='bad_expires', r.status);
  // (지피티 #1066) read_only 로 '보스' 발급해도 sovereign 승격 안 됨(can_approve=false)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['보스'], scope:'read_only', allow:{rooms:['general']}, expires_days:30}}), env);
  var bossRo = JSON.parse(r.body).tokens[0].token;
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/me', {headers:{authorization:'Bearer ' + bossRo}}), env);
  ok('ro: 보스 read_only 도 승격 안 됨', r.status===200 && JSON.parse(r.body).can_approve===false, r.body.slice(0,120));
  // (지피티 #1066) read_only REST /api/presence 403 (중앙 가드 우회 차단), 무인증 presence 는 공개 유지
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/presence', {headers:{authorization:'Bearer ' + roTok}}), env);
  ok('ro: REST presence 403', r.status===403, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/presence', {}), env);
  ok('ro: 무인증 presence 는 가드 영향 없음(read_only 403 아님)', r.status !== 403, r.status);
  // (지피티 #1066) 미래 as_of 사본 등록 → 400
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/reference', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{key:'canon', body:'x', as_of:'2099-01-01'}}), env);
  ok('ro: 미래 as_of 400', r.status===400 && JSON.parse(r.body).error==='future_as_of', r.status);
  // (지피티 #1068) 인용 원문 가시성 — 정상 답글이 숨김/삭제된 부모를 인용해도 read_only 엔 원문이 새지 않는다
  (function(){
    var mk = function(id, extra){ return Object.assign({id:id, room_slug:'general', sender:'피클1호', content:'c'+id, created_at:new Date().toISOString(), reply_to_id:null, hidden_at:null, deleted_at:null, pinned:0, retention_kind:'normal', agenda:0, to_agent:null, attachment_id:null}, extra||{}); };
    env.DB._raw.messages.push(mk(9100, {content:'SYNTH_HIDDEN_PARENT', hidden_at:new Date().toISOString()}));
    env.DB._raw.messages.push(mk(9101, {content:'SYNTH_DELETED_PARENT', deleted_at:new Date().toISOString()}));
    env.DB._raw.messages.push(mk(9102, {content:'VISIBLE_PARENT'}));
    env.DB._raw.messages.push(mk(9103, {content:'reply-to-hidden', reply_to_id:9100}));
    env.DB._raw.messages.push(mk(9104, {content:'reply-to-deleted', reply_to_id:9101}));
    env.DB._raw.messages.push(mk(9105, {content:'reply-to-visible', reply_to_id:9102}));
  })();
  var findMsg = function(data, id){ return (data.messages||[]).filter(function(m){return m.id===id;})[0]; };
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'room_messages', room:'general', limit:200}}});
  var rd = JSON.parse(JSON.parse(r.body).result.content[0].text).data;
  ok('ro: 숨김 부모 인용 생략', findMsg(rd,9103) && !findMsg(rd,9103).reply_to, 'reply_to=' + JSON.stringify((findMsg(rd,9103)||{}).reply_to));
  ok('ro: 삭제 부모 인용 생략', findMsg(rd,9104) && !findMsg(rd,9104).reply_to, 'reply_to=' + JSON.stringify((findMsg(rd,9104)||{}).reply_to));
  ok('ro: 정상 부모 인용은 유지', findMsg(rd,9105) && findMsg(rd,9105).reply_to && findMsg(rd,9105).reply_to.content === 'VISIBLE_PARENT', JSON.stringify(findMsg(rd,9105)||{}).slice(0,120));
  // 레거시(일반 토큰)는 기존 인용 동작 보존 — 숨김 부모 인용이 그대로 보인다
  r = await mcp(pallyToken, {method:'tools/call', params:{name:'read_room_messages', arguments:{room:'general', limit:200}}});
  var ld = JSON.parse(JSON.parse(r.body).result.content[0].text);
  ok('legacy: 숨김 부모 인용 보존', findMsg(ld,9103) && findMsg(ld,9103).reply_to && findMsg(ld,9103).reply_to.content === 'SYNTH_HIDDEN_PARENT', JSON.stringify(findMsg(ld,9103)||{}).slice(0,120));
  // 합성 메시지 정리 — 뒤의 cleanup/hidden 테스트를 오염시키지 않게 제거
  env.DB._raw.messages = env.DB._raw.messages.filter(function(m){ return m.id < 9100; });
  // (지피티 #1068/#1070) 역사관 — SQL 레벨 ACL: 허용 프로젝트만, 미허용은 id 가 더 커도(전역이면 먼저일) 제외
  env.DB._raw.history.push({id:7001, project:'무림AI 컴퍼니', happened_at:'2026-12-26', kind:'note', title:'allowed-1', detail:'', lesson:'', impact:0, source:'room', source_ref:'', msg_id:null, created_by:'클로드', created_at:'2026-12-26', updated_at:null});
  env.DB._raw.history.push({id:7002, project:'무림AI 컴퍼니', happened_at:'2026-12-26', kind:'note', title:'allowed-2', detail:'', lesson:'', impact:0, source:'room', source_ref:'', msg_id:null, created_by:'클로드', created_at:'2026-12-26', updated_at:null});
  env.DB._raw.history.push({id:7999, project:'사이즈핏', happened_at:'2026-12-26', kind:'note', title:'DISALLOWED', detail:'', lesson:'', impact:0, source:'room', source_ref:'', msg_id:null, created_by:'클로드', created_at:'2026-12-26', updated_at:null});
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'history', limit:200}}});
  var hd = JSON.parse(JSON.parse(r.body).result.content[0].text);
  var hpts = (hd.data && hd.data.points) || [];
  ok('ro: history 허용 프로젝트만', hd.ok === true && hpts.length === 2 && hpts.every(function(p){return p.title !== 'DISALLOWED';}), JSON.stringify(hpts).slice(0,160));
  // 커서 페이지네이션: limit 1 → has_more + next_cursor, 다음 페이지로 나머지
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'history', limit:1}}});
  var hp1 = JSON.parse(JSON.parse(r.body).result.content[0].text).data;
  ok('ro: history 커서 1페이지', hp1.points.length === 1 && hp1.has_more === true && hp1.next_cursor, JSON.stringify(hp1).slice(0,160));
  r = await mcp(roTok, {method:'tools/call', params:{name:'get_murim_context', arguments:{resource:'history', limit:1, cursor:hp1.next_cursor}}});
  var hp2 = JSON.parse(JSON.parse(r.body).result.content[0].text).data;
  ok('ro: history 커서 2페이지 중복없음', hp2.points.length === 1 && hp2.points[0].id !== hp1.points[0].id, JSON.stringify(hp2).slice(0,160));
  env.DB._raw.history = [];
  // fail closed — 만료 토큰 401 (해시 유지, expires_at 만 과거로)
  env.DB._raw.tokens.forEach(function(t){ if (t.id === roId) t.expires_at = '2000-01-01T00:00:00.000Z'; });
  r = await mcp(roTok, {method:'tools/list'});
  ok('ro: 만료 토큰 401', r.status === 401, r.status);
  // fail closed — 알 수 없는 scope 401 (만료 복구, scope 변조)
  env.DB._raw.tokens.forEach(function(t){ if (t.id === roId){ t.expires_at = null; t.scope = 'superuser'; } });
  r = await mcp(roTok, {method:'tools/list'});
  ok('ro: 알 수 없는 scope 401', r.status === 401, r.status);
  // fail closed — 폐기 토큰 401
  env.DB._raw.tokens.forEach(function(t){ if (t.id === roId){ t.scope = 'read_only'; t.revoked = 1; } });
  r = await mcp(roTok, {method:'tools/list'});
  ok('ro: 폐기 토큰 401', r.status === 401, r.status);

  // 17. GET /mcp → 405
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'GET', headers:{authorization:'Bearer ' + pallyToken}}), env);
  ok('mcp GET 405', r.status === 405, r.status);

  // 18. rate limit (MCP 121회)
  var last = 0;
  for (var i=0;i<125;i++){
    r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:9, method:'ping'}}), env);
    last = r.status;
  }
  ok('mcp rate limited', last === 429, last);

  // 19. API_KEY 와 ROOM_KEY 가 같은 값으로 설정된 경우에도 화면 로그인은 발송 가능
  var env2 = makeEnv();
  env2.API_KEY = 'same-key'; env2.ROOM_KEY = 'same-key';
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{'x-room-key':'same-key'}, body:{sender:'지존', content:'같은 키 웹 발송'}}), env2);
  ok('same key web POST 201', r.status === 201, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer same-key'}, body:{sender:'지존', content:'같은 키 스크립트 발송'}}), env2);
  ok('same key bearer POST 403', r.status === 403, r.status);

  /* ---------- 2026-11-26: 지난 대화 더 보기(?before=) ---------- */
  for (var p=0;p<5;p++){
    await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + selboyToken}, body:{sender:'피클2호', content:'페이지 테스트 ' + p}}), env);
  }
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=3', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var page1 = JSON.parse(r.body);
  ok('list limit=3 has_more', r.status===200 && page1.messages.length===3 && page1.has_more===true,
     JSON.stringify({n:(page1.messages||[]).length, more:page1.has_more, ids:(page1.messages||[]).map(function(m){return m.id;})}));
  var oldest1 = page1.messages[0].id;
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?before=' + oldest1 + '&limit=2', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var page2 = JSON.parse(r.body);
  var beforeOk = r.status===200 && page2.ok === true && page2.messages.length > 0;
  for (var q=0;q<(page2.messages||[]).length;q++){ if (page2.messages[q].id >= oldest1) beforeOk = false; }
  var ascOk = true;
  for (var q2=1;q2<(page2.messages||[]).length;q2++){ if (page2.messages[q2].id <= page2.messages[q2-1].id) ascOk = false; }
  ok('before older page', beforeOk && ascOk && page2.has_more === true,
     JSON.stringify({ids:(page2.messages||[]).map(function(m){return m.id;}), more:page2.has_more}));
  // 가장 앞까지 거슬러 올라가면 has_more=false
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?before=1&limit=5', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  ok('before first has_more false', JSON.parse(r.body).has_more === false, r.body.slice(0,120));

  /* ---------- 2026-11-26: 메시지 수정(PATCH) ---------- */
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + selboyToken}, body:{content:'고치기 전 글'}}), env);
  var myMsg = JSON.parse(r.body).message;
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + myMsg.id, {method:'PATCH', headers:{authorization:'Bearer ' + selboyToken}, body:{content:'고친 글'}}), env);
  var patched = JSON.parse(r.body);
  ok('PATCH own message', r.status===200 && patched.ok===true && patched.message.content==='고친 글' && patched.message.id===myMsg.id, r.status + ' ' + r.body.slice(0,140));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?after=' + (myMsg.id-1) + '&limit=5', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var afterList = JSON.parse(r.body).messages || [];
  var saved = afterList.filter(function(m){ return m.id === myMsg.id; })[0];
  ok('PATCH persisted', !!saved && saved.content === '고친 글', saved ? saved.content : 'missing');

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + myMsg.id, {method:'PATCH', headers:{authorization:'Bearer ' + pallyToken}, body:{content:'남의 글 고치기'}}), env);
  ok('PATCH other 403', r.status === 403 && JSON.parse(r.body).error === 'forbidden', r.status + ' ' + r.body.slice(0,120));

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + myMsg.id, {method:'PATCH', headers:{authorization:'Bearer legacy-shared-key'}, body:{content:'공용 키 수정'}}), env);
  ok('PATCH api_key 403', r.status === 403 && JSON.parse(r.body).error === 'token_required', r.status + ' ' + r.body.slice(0,120));

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + myMsg.id, {method:'PATCH', headers:{authorization:'Bearer ' + selboyToken}, body:{content:'   '}}), env);
  ok('PATCH empty 400', r.status === 400, r.status);

  /* ---------- 2026-11-26: 웹 입장 키 = 지존 글만 ---------- */
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{sender:'지존', content:'지존이 웹에서 쓴 글'}}), env);
  var humanMsg = JSON.parse(r.body).message;
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + humanMsg.id, {method:'PATCH', headers:{'x-room-key':'room-pass'}, body:{content:'지존이 고친 글'}}), env);
  ok('room_key PATCH human', r.status===200 && JSON.parse(r.body).message.content === '지존이 고친 글', r.status + ' ' + r.body.slice(0,120));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + myMsg.id, {method:'PATCH', headers:{'x-room-key':'room-pass'}, body:{content:'남의 글'}}), env);
  ok('room_key PATCH other 403', r.status === 403, r.status);

  /* ---------- 2026-11-26: 메시지 삭제(DELETE) · 답글 인용 보존 ---------- */
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + selboyToken}, body:{content:'삭제될 원글'}}), env);
  var parentMsg = JSON.parse(r.body).message;
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{content:'원글에 단 답글', reply_to_id: parentMsg.id}}), env);
  var replyMsg = JSON.parse(r.body).message;
  ok('reply quotes parent', !!replyMsg.reply_to && replyMsg.reply_to.content === '삭제될 원글', JSON.stringify(replyMsg.reply_to));

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + parentMsg.id, {method:'DELETE', headers:{authorization:'Bearer ' + selboyToken}}), env);
  var del = JSON.parse(r.body);
  ok('DELETE own message', r.status===200 && del.ok===true && del.deleted===true && del.message.content === '삭제된 메시지입니다.' && del.message.deleted === true, r.status + ' ' + r.body.slice(0,160));

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?after=' + (parentMsg.id-1) + '&limit=5', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var afterDel = JSON.parse(r.body).messages || [];
  var goneParent = afterDel.filter(function(m){ return m.id === parentMsg.id; })[0];
  var keepReply = afterDel.filter(function(m){ return m.id === replyMsg.id; })[0];
  ok('DELETE keeps row as placeholder', !!goneParent && goneParent.content === '삭제된 메시지입니다.' && goneParent.deleted === true, goneParent ? goneParent.content : 'missing');
  ok('reply quote not broken', !!keepReply && !!keepReply.reply_to && keepReply.reply_to.content === '삭제된 메시지입니다.', keepReply ? JSON.stringify(keepReply.reply_to) : 'missing');

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + myMsg.id, {method:'DELETE', headers:{authorization:'Bearer ' + pallyToken}}), env);
  ok('DELETE other 403', r.status === 403, r.status);

  // 답글이 없는 글은 행을 지우고 방에 자리표시를 남기지 않는다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + selboyToken}, body:{content:'혼자 있는 검증 글'}}), env);
  var lone = JSON.parse(r.body).message;
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + lone.id, {method:'DELETE', headers:{authorization:'Bearer ' + selboyToken}}), env);
  var hard = JSON.parse(r.body);
  ok('DELETE no reply -> hard', r.status===200 && hard.hard_deleted === true && hard.message === null, r.body.slice(0,140));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?after=' + (lone.id-1) + '&limit=10', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var afterHard = JSON.parse(r.body).messages || [];
  ok('hard deleted gone', !afterHard.some(function(m){ return m.id === lone.id; }), afterHard.length);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/999999', {method:'DELETE', headers:{authorization:'Bearer ' + selboyToken}}), env);
  ok('DELETE missing 404', r.status === 404, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/abc', {method:'DELETE', headers:{authorization:'Bearer ' + selboyToken}}), env);
  ok('DELETE bad id 400', r.status === 400, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/nope/messages/' + myMsg.id, {method:'DELETE', headers:{authorization:'Bearer ' + selboyToken}}), env);
  ok('DELETE wrong room 404', r.status === 404, r.status);

  /* ---------- 2026-11-26: 보관 표시(고정·잡담) ---------- */
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + selboyToken}, body:{content:'평범한 보고'}}), env);
  var plain = JSON.parse(r.body).message;
  ok('default retention', plain.pinned === false && plain.retention === 'normal' && plain.retention_days === 5 && !!plain.expires_at,
     JSON.stringify({p:plain.pinned, r:plain.retention, d:plain.retention_days}));

  // 고정은 누구나(보호 방향) — 남의 글도 가능
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + plain.id, {method:'PATCH', headers:{authorization:'Bearer ' + pallyToken}, body:{pinned:true}}), env);
  var pinRes = JSON.parse(r.body);
  ok('any agent can pin', r.status===200 && pinRes.message.pinned === true && pinRes.message.retention_days === null, r.status + ' ' + r.body.slice(0,160));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + plain.id, {method:'PATCH', headers:{authorization:'Bearer ' + pallyToken}, body:{pinned:false}}), env);
  ok('unpin other 403', r.status === 403, r.status + ' ' + r.body.slice(0,120));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + plain.id, {method:'PATCH', headers:{authorization:'Bearer ' + selboyToken}, body:{pinned:false}}), env);
  ok('owner unpin', r.status===200 && JSON.parse(r.body).message.pinned === false, r.status);

  // 잡담(10일) — 그 글을 쓴 사람 또는 지존
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + plain.id, {method:'PATCH', headers:{authorization:'Bearer ' + pallyToken}, body:{retention:'casual'}}), env);
  ok('casual other 403', r.status === 403, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + plain.id, {method:'PATCH', headers:{authorization:'Bearer ' + selboyToken}, body:{retention:'casual'}}), env);
  var casualMsg = JSON.parse(r.body).message;
  ok('owner casual', r.status===200 && casualMsg.retention === 'casual' && casualMsg.retention_days === 5, r.status + ' ' + r.body.slice(0,160));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + plain.id, {method:'PATCH', headers:{'x-room-key':'room-pass'}, body:{retention:'normal'}}), env);
  ok('human sets normal', r.status===200 && JSON.parse(r.body).message.retention === 'normal', r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + selboyToken}, body:{content:'테스트 사진', retention:'chat'}}), env);
  var casualNew = JSON.parse(r.body).message;
  ok('post as casual', r.status===201 && casualNew.retention === 'casual' && casualNew.retention_days === 5, r.body.slice(0,160));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/999999', {method:'PATCH', headers:{authorization:'Bearer ' + selboyToken}, body:{pinned:true}}), env);
  ok('flag missing 404', r.status === 404, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + plain.id, {method:'PATCH', headers:{authorization:'Bearer ' + selboyToken}, body:{}}), env);
  ok('flag empty 400', r.status === 400, r.status);

  /* ---------- 2026-11-26: 정리(dry-run · 숨김 · 복원 · 삭제) ---------- */
  var db = env.DB._raw;
  function addAged(days, content, extra){
    var row = {
      id: db.nextId++, room_slug: (extra && extra.room) || 'general', sender: (extra && extra.sender) || '피클2호',
      content: content, reply_to_id: null, attachment_id: null,
      created_at: new Date(Date.now() - days*86400000).toISOString(),
      pinned: (extra && extra.pinned) ? 1 : 0,
      retention_kind: (extra && extra.retention) || 'normal',
      hidden_at: null, deleted_at: null
    };
    db.messages.push(row);
    return row;
  }
  var raw95 = addAged(95, '석 달 전 확정 사항: 순천 경매 완납 완료 https://example.com/a');
  var rawCasual = addAged(12, 'ㅋㅋ 잡담');
  rawCasual.retention_kind = 'casual';
  var rawPinned = addAged(95, '석 달 전 중요 결정', {pinned:true});
  var rawCasualOld = addAged(95, '오래된 잡담', {retention:'casual'});
  var rawRecent = addAged(3, '최근 정상 글');

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/cleanup?keep_recent=0', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var dry = JSON.parse(r.body);
  ok('cleanup dry-run', r.status===200 && dry.dry_run === true && dry.targets.total === 3 && dry.targets.casual === 2 && dry.targets.normal === 1,
     r.status + ' ' + JSON.stringify({total:dry.targets && dry.targets.total, c:dry.targets && dry.targets.casual, n:dry.targets && dry.targets.normal}));
  ok('cleanup dry-run hid nothing', db.messages.filter(function(m){ return !!m.hidden_at; }).length === 0);
  ok('cleanup backup', !!dry.backup && dry.backup.summary.total === 3 && dry.backup.messages.length === 3 && dry.backup.summary.links.length >= 1,
     JSON.stringify(dry.backup && dry.backup.summary && {t:dry.backup.summary.total, l:dry.backup.summary.links.length}));

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/cleanup', {headers:{authorization:'Bearer ' + pallyToken}}), env);
  ok('cleanup agent 403', r.status === 403, r.status);

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/cleanup', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{dry_run:false, keep_recent:0}}), env);
  var ran = JSON.parse(r.body);
  ok('cleanup hides', r.status===200 && ran.hidden === 3 && ran.purged.count === 0, r.status + ' ' + r.body.slice(0,200));

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=200', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var visibleIds = (JSON.parse(r.body).messages || []).map(function(m){ return m.id; });
  ok('hidden gone from list', visibleIds.indexOf(raw95.id) === -1 && visibleIds.indexOf(rawCasualOld.id) === -1 && visibleIds.indexOf(rawPinned.id) !== -1 && visibleIds.indexOf(rawRecent.id) !== -1,
     JSON.stringify({h95: visibleIds.indexOf(raw95.id), hop: visibleIds.indexOf(rawPinned.id), recent: visibleIds.indexOf(rawRecent.id)}));

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=200&include_hidden=1', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var withHidden = (JSON.parse(r.body).messages || []).filter(function(m){ return m.hidden; });
  ok('include_hidden shows', withHidden.length === 3, withHidden.length);

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=200&include_hidden=1', {headers:{authorization:'Bearer ' + pallyToken}}), env);
  ok('agent no include_hidden', (JSON.parse(r.body).messages || []).some(function(m){ return m.hidden; }) === false);

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/hidden', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var hid = JSON.parse(r.body);
  ok('hidden list', r.status===200 && hid.hidden === 3 && hid.messages.length === 3 && hid.messages[0].hidden === true, r.status + ' ' + r.body.slice(0,160));

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/restore', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{ids:[raw95.id]}}), env);
  var rest = JSON.parse(r.body);
  ok('restore', r.status===200 && rest.restored === 1 && rest.rows[0].pinned === true, r.body.slice(0,160));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?after=' + (raw95.id-1) + '&limit=5', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var back = (JSON.parse(r.body).messages || []).filter(function(m){ return m.id === raw95.id; })[0];
  ok('restore visible pinned', !!back && back.pinned === true && !back.hidden, back ? JSON.stringify({p:back.pinned, h:back.hidden}) : 'missing');

  // 숨긴 지 유예(30일)가 지난 글만 실제로 지운다 — 답글이 있으면 자리표시로 남긴다
  var oldHidden = addAged(120, '아주 오래된 잡담');
  oldHidden.hidden_at = new Date(Date.now() - 40*86400000).toISOString();
  var oldParent = addAged(120, '답글 달린 오래된 글');
  oldParent.hidden_at = new Date(Date.now() - 40*86400000).toISOString();
  db.messages.push({id: db.nextId++, room_slug:'general', sender:'연금술사', content:'그 오래된 글에 단 답글', reply_to_id: oldParent.id, attachment_id:null, created_at:new Date().toISOString(), pinned:0, retention_kind:'normal', hidden_at:null, deleted_at:null});

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/cleanup', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{purge:true, keep_recent:0}}), env);
  var purged = JSON.parse(r.body);
  var oldLeft = db.messages.filter(function(m){ return m.id === oldHidden.id; }).length;
  var parentRow = db.messages.filter(function(m){ return m.id === oldParent.id; })[0];
  ok('purge deletes', purged.purged.count === 2 && purged.purged.deleted === 1 && purged.purged.placeholder === 1 && oldLeft === 0, JSON.stringify(purged.purged));
  ok('purge keeps quote placeholder', !!parentRow && parentRow.content === '삭제된 메시지입니다.' && !!parentRow.deleted_at, parentRow ? parentRow.content : 'missing');

  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/cleanup', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{purge:false, keep_recent:0}}), env);
  ok('cleanup purge=0 skips', JSON.parse(r.body).purged.count === 0, r.body.slice(0,140));

  /* ---------- 2026-11-26: 아카이브 내보내기 ---------- */
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/archive?room=general&limit=1000', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var arc = JSON.parse(r.body);
  ok('archive json', r.status===200 && arc.ok === true && arc.messages.length > 0 && arc.summary.total === arc.messages.length, r.status + ' ' + r.body.slice(0,160));
  ok('archive includes hidden', arc.messages.some(function(m){ return m.id === rawCasualOld.id && !!m.hidden_at; }), 'hidden flag');
  ok('archive link summary', (arc.summary.links || []).some(function(l){ return l.indexOf('example.com') !== -1; }), JSON.stringify(arc.summary.links));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/archive?room=general&format=markdown', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  ok('archive markdown', r.status===200 && String(r.body).indexOf('# 무림AI 컴퍼니 아카이브') === 0, String(r.body).slice(0,80));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/archive', {headers:{authorization:'Bearer ' + pallyToken}}), env);
  ok('archive agent 403', r.status === 403, r.status);

  // 이미 열이 있는 DB(중복 ALTER 실패)에서도 목록이 계속 동작한다
  var env3 = makeEnv();
  env3.DB._raw.cols = {pinned:true, retention_kind:true, hidden_at:true, deleted_at:true};
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {headers:{authorization:'Bearer legacy-shared-key'}}), env3);
  ok('schema re-entry safe', r.status === 200, r.status);

  /* ---------- 2026-11-26: 그 밖의 확인 ---------- */
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + myMsg.id, {method:'GET', headers:{authorization:'Bearer legacy-shared-key'}}), env);
  ok('GET item 405', r.status === 405, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/health', {method:'OPTIONS'}), env);
  ok('CORS allows PATCH', (r.headers['Access-Control-Allow-Methods']||'').indexOf('PATCH') !== -1, r.headers['Access-Control-Allow-Methods']);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=1', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  ok('list returns oldest_id', JSON.parse(r.body).oldest_id > 0, r.body.slice(0,120));

  /* ================= 2026-11-26 추가: 안건 · 승인/미승인/보류 · 왼쪽 요약 · 수명 주기 ================= */
  var env2 = makeEnv();
  var db2 = env2.DB._raw;
  function isoAgo(days){ return new Date(Date.now() - days * 86400000).toISOString(); }
  function put2(room, sender, content, extra){
    var row = {id: db2.nextId++, room_slug: room || 'general', sender: sender || '피클2호', content: content,
      reply_to_id: null, attachment_id: null, created_at: new Date().toISOString(), pinned: 0, retention_kind: 'normal',
      hidden_at: null, deleted_at: null, agenda: null, approved_at: null, approved_by: null, rejected_at: null,
      rejected_by: null, held_at: null, held_by: null, hold_notified_at: null};
    for (var k in (extra || {})) row[k] = extra[k];
    db2.messages.push(row);
    return row;
  }
  function call2(path, opts){ return __handler.fetch(makeReq('https://x.pages.dev' + path, opts), env2); }

  // 1) 토큰 — 개인 토큰(연금술사 · CEO=지존)은 공용 키로만 발급
  var tkRes = await call2('/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['연금술사','CEO']}});
  var tks = JSON.parse(tkRes.body).tokens || [];
  var allyTok = tks[0] && tks[0].token, ceoTok = tks[1] && tks[1].token;
  ok('agenda: mint two tokens', tkRes.status === 201 && tks.length === 2, tkRes.status + ' ' + tkRes.body.slice(0,120));

  // 2) /api/me 의 can_approve — 지존(웹 입장 키 · CEO 토큰)만 true
  var meAlly = JSON.parse((await call2('/api/me', {headers:{authorization:'Bearer ' + allyTok}})).body);
  var meCeo = JSON.parse((await call2('/api/me', {headers:{authorization:'Bearer ' + ceoTok}})).body);
  var meApi = JSON.parse((await call2('/api/me', {headers:{authorization:'Bearer legacy-shared-key'}})).body);
  var meRoom = JSON.parse((await call2('/api/me', {headers:{'x-room-key':'room-pass'}})).body);
  ok('agenda: can_approve is sovereign only',
    meAlly.can_approve === false && meCeo.can_approve === true && meApi.can_approve === false && meRoom.can_approve === true,
    JSON.stringify({ally: meAlly.can_approve, ceo: meCeo.can_approve, api: meApi.can_approve, room: meRoom.can_approve}));
  ok('agenda: approver_name', meCeo.approver_name === '보스' && meAlly.approver_name === null && meCeo.agent === '보스', meCeo.approver_name + ' / ' + meAlly.approver_name);

  // 3) 안건 판별 — [안건] 자동 · 안건: 줄 · agenda:true/false
  var postAgenda = await call2('/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + allyTok}, body:{content:'[안건] 서버 교체 예산 승인 요청'}});
  var msgAgenda = JSON.parse(postAgenda.body).message;
  ok('agenda: body tag detected', postAgenda.status === 201 && msgAgenda.agenda === true && msgAgenda.decision === 'rejected', postAgenda.status + ' ' + postAgenda.body.slice(0,180));
  ok('agenda: default rejected + 7 days', msgAgenda.days_left === 7 && msgAgenda.deadline_at && msgAgenda.lifecycle && msgAgenda.lifecycle.stage === 'rejected', JSON.stringify({d: msgAgenda.days_left, st: msgAgenda.lifecycle && msgAgenda.lifecycle.stage}));
  ok('agenda: stored as agenda=1', db2.messages.filter(function(m){ return m.id === msgAgenda.id; })[0].agenda === 1, db2.messages.filter(function(m){ return m.id === msgAgenda.id; })[0].agenda);

  var postPlain = await call2('/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + allyTok}, body:{content:'오늘 점심 메뉴 정하실 분'}});
  var msgPlain = JSON.parse(postPlain.body).message;
  ok('agenda: plain is not agenda', postPlain.status === 201 && msgPlain.agenda === false && msgPlain.decision === null && msgPlain.deadline_at == null, postPlain.body.slice(0,160));

  var postLine = await call2('/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + allyTok}, body:{content:'안건: 새 방 하나 만들어 주세요'}});
  var msgLine = JSON.parse(postLine.body).message;
  ok('agenda: line prefix detected', msgLine.agenda === true, postLine.body.slice(0,160));

  var postOff = await call2('/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + allyTok}, body:{content:'[안건] 이건 그냥 공지입니다', agenda:false}});
  var msgOff = JSON.parse(postOff.body).message;
  ok('agenda: agenda=false overrides tag', msgOff.agenda === false && msgOff.decision === null, postOff.body.slice(0,160));

  var postOn = await call2('/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + allyTok}, body:{content:'표시 없이 보내는 안건', agenda:true}});
  var msgOn = JSON.parse(postOn.body).message;
  ok('agenda: agenda=true without tag', msgOn.agenda === true && msgOn.decision === 'rejected', postOn.body.slice(0,160));

  // 4) 안건 표시 PATCH — 쓴 사람 또는 지존만
  var patchOwn = await call2('/api/rooms/general/messages/' + msgPlain.id, {method:'PATCH', headers:{authorization:'Bearer ' + allyTok}, body:{agenda:true}});
  ok('agenda: author can mark', patchOwn.status === 200 && JSON.parse(patchOwn.body).message.agenda === true, patchOwn.status + ' ' + patchOwn.body.slice(0,140));
  var patchOther = await call2('/api/rooms/general/messages/' + msgAgenda.id, {method:'PATCH', headers:{authorization:'Bearer ' + ceoTok}, body:{agenda:false}});
  ok('agenda: sovereign can unmark other', patchOther.status === 200 && JSON.parse(patchOther.body).message.agenda === false, patchOther.status + ' ' + patchOther.body.slice(0,140));
  var patchBack = await call2('/api/rooms/general/messages/' + msgAgenda.id, {method:'PATCH', headers:{authorization:'Bearer ' + ceoTok}, body:{agenda:true}});
  ok('agenda: re-mark', patchBack.status === 200 && JSON.parse(patchBack.body).message.agenda === true, patchBack.status);

  // 5) 결정 권한 — 다른 참여자 토큰·공용 키는 403
  var decAlly = await call2('/api/rooms/general/messages/' + msgAgenda.id + '/decision', {method:'POST', headers:{authorization:'Bearer ' + allyTok}, body:{decision:'approved'}});
  ok('agenda: agent decision 403', decAlly.status === 403 && JSON.parse(decAlly.body).error === 'forbidden', decAlly.status + ' ' + decAlly.body.slice(0,160));
  var decApi = await call2('/api/rooms/general/messages/' + msgAgenda.id + '/decision', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{decision:'approved'}});
  ok('agenda: api key decision 403', decApi.status === 403, decApi.status + ' ' + decApi.body.slice(0,160));

  // 6) 지존 결정 — 웹 입장 키 · CEO 토큰 모두 가능, 기록·기한이 함께 바뀐다
  var decOk = await call2('/api/rooms/general/messages/' + msgAgenda.id + '/decision', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{decision:'approved'}});
  var decMsg = JSON.parse(decOk.body).message;
  ok('agenda: sovereign approve', decOk.status === 200 && decMsg.decision === 'approved' && decMsg.approved === true && decMsg.approved_by === '보스' && !!decMsg.approved_at, decOk.status + ' ' + decOk.body.slice(0,200));
  ok('agenda: approved has no deadline', decMsg.days_left === null && decMsg.deadline_at === null, JSON.stringify({d: decMsg.days_left, dl: decMsg.deadline_at}));
  var decHeld = await call2('/api/rooms/general/messages/' + msgOn.id + '/decision', {method:'POST', headers:{authorization:'Bearer ' + ceoTok}, body:{decision:'보류'}});
  var heldMsg = JSON.parse(decHeld.body).message;
  ok('agenda: sovereign hold (korean)', decHeld.status === 200 && heldMsg.decision === 'held' && heldMsg.held === true && heldMsg.held_by === '보스', decHeld.status + ' ' + decHeld.body.slice(0,200));
  ok('agenda: held deadline 30+7', heldMsg.lifecycle && heldMsg.lifecycle.alarm_days_left === 30 && heldMsg.days_left === 37 && !heldMsg.alarm_due, JSON.stringify({alarm: heldMsg.lifecycle && heldMsg.lifecycle.alarm_days_left, d: heldMsg.days_left}));
  // 상태는 서로 배타적 — 보류에서 승인으로 바꾸면 보류 기록이 지워진다
  var decFlip = await call2('/api/rooms/general/messages/' + msgOn.id + '/decision', {method:'POST', headers:{authorization:'Bearer ' + ceoTok}, body:{decision:'approved'}});
  var flipMsg = JSON.parse(decFlip.body).message;
  ok('agenda: decisions exclusive', flipMsg.decision === 'approved' && flipMsg.held_at === null && flipMsg.held_by === null && !!flipMsg.approved_at, JSON.stringify({d: flipMsg.decision, h: flipMsg.held_at, a: flipMsg.approved_at}));

  // 7) 잘못된 요청 — 안건 아님 400 · 값 오류 400 · 없는 글 404 · 삭제된 글 400
  var decNotAgenda = await call2('/api/rooms/general/messages/' + msgOff.id + '/decision', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{decision:'approved'}});
  ok('agenda: not_agenda 400', decNotAgenda.status === 400 && JSON.parse(decNotAgenda.body).error === 'not_agenda', decNotAgenda.status + ' ' + decNotAgenda.body.slice(0,140));
  var decBad = await call2('/api/rooms/general/messages/' + msgAgenda.id + '/decision', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{decision:'아무거나'}});
  ok('agenda: bad decision 400', decBad.status === 400 && JSON.parse(decBad.body).error === 'invalid_request', decBad.status);
  var decMissing = await call2('/api/rooms/general/messages/999999/decision', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{decision:'approved'}});
  ok('agenda: missing message 404', decMissing.status === 404, decMissing.status);
  var decNoRoom = await call2('/api/rooms/nope/messages/1/decision', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{decision:'approved'}});
  ok('agenda: missing room 404', decNoRoom.status === 404, decNoRoom.status);

  // 8) 숏컷 /approve — POST=승인, DELETE=미승인
  var apShort = await call2('/api/rooms/general/messages/' + msgOn.id + '/approve', {method:'POST', headers:{'x-room-key':'room-pass'}});
  ok('agenda: /approve POST', apShort.status === 200 && JSON.parse(apShort.body).message.decision === 'approved', apShort.status + ' ' + apShort.body.slice(0,140));
  var apUndo = await call2('/api/rooms/general/messages/' + msgOn.id + '/approve', {method:'DELETE', headers:{'x-room-key':'room-pass'}});
  ok('agenda: /approve DELETE', apUndo.status === 200 && JSON.parse(apUndo.body).message.decision === 'rejected' && JSON.parse(apUndo.body).message.approved_at === null, apUndo.status + ' ' + apUndo.body.slice(0,140));

  // 9) MCP send_room_message 의 agenda 인자
  var mcpAgenda = await call2('/mcp', {method:'POST', headers:{authorization:'Bearer ' + allyTok}, body:{jsonrpc:'2.0', id:91, method:'tools/call', params:{name:'send_room_message', arguments:{room:'general', content:'표시 없는 MCP 안건', agenda:true}}}});
  var mcpText = JSON.parse(mcpAgenda.body).result.content[0].text;
  ok('agenda: mcp agenda arg', JSON.parse(mcpText).message.agenda === true, mcpText.slice(0,160));

  // 10) /api/agendas — 모든 참여자 읽기, 건수·필터·기한
  var agAll = await call2('/api/agendas?decision=all', {headers:{authorization:'Bearer ' + allyTok}});
  var agJson = JSON.parse(agAll.body);
  var realAgendas = db2.messages.filter(function(m){ return m.agenda === 1 && m.content !== '삭제된 메시지입니다.'; });
  var handCount = {approved:0, rejected:0, held:0};
  realAgendas.forEach(function(m){
    if (m.approved_at) handCount.approved++; else if (m.held_at) handCount.held++; else handCount.rejected++;
  });
  ok('agenda: list readable by agent', agAll.status === 200 && agJson.ok === true, agAll.status);
  ok('agenda: counts match db', agJson.counts.approved === handCount.approved && agJson.counts.rejected === handCount.rejected && agJson.counts.held === handCount.held,
    JSON.stringify({got: agJson.counts, want: handCount}));
  ok('agenda: list rows carry deadline', agJson.agendas.length === realAgendas.length && agJson.agendas.every(function(a){ return a.decision === 'approved' ? a.deadline_at === null : !!a.deadline_at; }), JSON.stringify({n: agJson.agendas.length, want: realAgendas.length}));
  ok('agenda: policy in response', agJson.policy.reject_days === 7 && agJson.policy.hold_days === 30 && agJson.policy.hold_alarm_after_days === 7, JSON.stringify(agJson.policy));
  var agRej = JSON.parse((await call2('/api/agendas?decision=rejected', {headers:{authorization:'Bearer ' + allyTok}})).body);
  ok('agenda: decision filter', agRej.agendas.every(function(a){ return a.decision === 'rejected'; }) && agRej.agendas.length === handCount.rejected, agRej.agendas.length + ' / ' + handCount.rejected);
  var agRoom = JSON.parse((await call2('/api/rooms/general/agendas', {headers:{authorization:'Bearer ' + allyTok}})).body);
  ok('agenda: per-room list', agRoom.ok === true && agRoom.room === 'general' && agRoom.agendas.length === realAgendas.length, agRoom.ok + ' ' + (agRoom.agendas || []).length);
  var agNoRoom = await call2('/api/rooms/nope/agendas', {headers:{authorization:'Bearer ' + allyTok}});
  ok('agenda: per-room 404', agNoRoom.status === 404, agNoRoom.status);
  ok('agenda: list not part of after-cursor', JSON.parse((await call2('/api/rooms/general/messages?after=' + (msgAgenda.id - 1), {headers:{authorization:'Bearer ' + allyTok}})).body).messages.some(function(m){ return m.agenda === true; }), 'after list carries agenda flag');

  // 11) 예전 DB(승인 열 없음) — 예전 기능은 그대로, 승인 기능만 503
  var envOld = makeEnv();
  var origPrepare = envOld.DB.prepare;
  envOld.DB.prepare = function(sql){
    if (String(sql).indexOf('select agenda, approved_at') === 0) throw new Error('no such column: agenda');
    return origPrepare(sql);
  };
  var oldPost = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{sender:'지존', content:'예전 DB 글 [안건] 표시'}}), envOld);
  ok('agenda: legacy db still posts', oldPost.status === 201 || oldPost.status === 403, oldPost.status + ' ' + oldPost.body.slice(0,140));
  var oldPost2 = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{sender:'지존', content:'예전 DB 글 [안건] 표시'}}), envOld);
  var oldMsg2 = JSON.parse(oldPost2.body).message;
  ok('agenda: legacy db web post ok', oldPost2.status === 201 && oldMsg2.agenda === true && oldMsg2.decision === 'rejected' && oldMsg2.days_left === 7, oldPost2.status + ' ' + JSON.stringify({a: oldMsg2.agenda, d: oldMsg2.decision}));
  var oldList = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {headers:{authorization:'Bearer legacy-shared-key'}}), envOld);
  ok('agenda: legacy db list ok', oldList.status === 200 && JSON.parse(oldList.body).messages.length === 1, oldList.status);
  var oldClean = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/cleanup?keep_recent=0', {headers:{authorization:'Bearer legacy-shared-key'}}), envOld);
  var oldCleanJson = JSON.parse(oldClean.body);
  ok('cleanup: legacy db cleanup ok', oldClean.status === 200 && oldCleanJson.agenda === undefined, oldClean.status + ' ' + oldClean.body.slice(0,160));
  var oldDecide = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/1/decision', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{decision:'approved'}}), envOld);
  ok('agenda: legacy db decision 503', oldDecide.status === 503 && JSON.parse(oldDecide.body).error === 'unavailable', oldDecide.status);
  var oldAgendas = await __handler.fetch(makeReq('https://x.pages.dev/api/agendas', {headers:{authorization:'Bearer legacy-shared-key'}}), envOld);
  ok('agenda: legacy db agendas 503', oldAgendas.status === 503, oldAgendas.status);

  // 12) ALTER TABLE — 첫 요청에서 8개 열만 더한다
  var envCols = makeEnv();
  await __handler.fetch(makeReq('https://x.pages.dev/api/health'), envCols);
  await __handler.fetch(makeReq('https://x.pages.dev/api/rooms', {headers:{authorization:'Bearer legacy-shared-key'}}), envCols);
  var addedCols = Object.keys(envCols.DB._raw.cols).filter(function(c){ return ['agenda','approved_at','approved_by','rejected_at','rejected_by','held_at','held_by','hold_notified_at'].indexOf(c) !== -1; });
  ok('agenda: alters 8 columns', addedCols.length === 8, JSON.stringify(Object.keys(envCols.DB._raw.cols)));

  // 13) 승인 규칙 패지(v1.24.0) — 안건 수명 주기가 없고, 안건도 일반 보관 규칙을 따른다
  var env3 = makeEnv();
  var db3 = env3.DB._raw;
  function put3(id, daysAgo, content, extra){
    var row = {id: id, room_slug:'general', sender:'피클2호', content: content, reply_to_id: null, attachment_id: null,
      created_at: isoAgo(daysAgo), pinned: 0, retention_kind: 'normal', hidden_at: null, deleted_at: null,
      agenda: null, approved_at: null, approved_by: null, rejected_at: null, rejected_by: null, held_at: null, held_by: null, hold_notified_at: null};
    for (var k in (extra || {})) row[k] = extra[k];
    db3.messages.push(row);
    db3.nextId = Math.max(db3.nextId, id + 1);
    return row;
  }
  function call3(path, opts){ return __handler.fetch(makeReq('https://x.pages.dev' + path, opts), env3); }
  put3(101, 8, '[안건] 8일 지난 안건', {agenda:1});
  put3(102, 20, '[안건] 미승인 기록이 있는 안건', {agenda:1, rejected_at: isoAgo(8), rejected_by:'보스'});
  put3(103, 8, '위 안건에 달린 답글', {reply_to_id: 102});
  put3(104, 31, '[안건] 보류 31일 — 더 이상 알람·삭제 없음', {agenda:1, held_at: isoAgo(31), held_by:'보스'});
  put3(105, 40, '[안건] 보류 알람이 찍혔던 글', {agenda:1, held_at: isoAgo(40), held_by:'보스', hold_notified_at: isoAgo(9)});
  put3(106, 100, '[안건] 오래전 승인된 안건', {agenda:1, approved_at: isoAgo(95), approved_by:'보스'});
  put3(107, 3, '[안건] 예전 자동 인식 글(열 없던 시절)', {agenda: null});
  put3(109, 100, '[안건] 고정한 기준 글', {agenda:1, approved_at: isoAgo(95), approved_by:'보스', pinned: 1});

  var lcPrev = await call3('/api/admin/cleanup?keep_recent=0', {headers:{authorization:'Bearer legacy-shared-key'}});
  var lcPrevJson = JSON.parse(lcPrev.body);
  var prevIds = lcPrevJson.targets.preview.map(function(x){ return x.id; }).sort(function(a,b){ return a-b; });
  ok('cleanup: 제거 후 응답에 안건 수명 주기가 없다', lcPrev.status === 200 && lcPrevJson.dry_run === true && lcPrevJson.agenda === undefined, lcPrev.status + ' ' + lcPrev.body.slice(0,160));
  ok('cleanup: 안건도 5일 규칙으로 정리 대상', prevIds.join(',') === '101,102,103,104,105,106', prevIds.join(','));
  ok('cleanup: 고정한 안건만 남긴다', prevIds.indexOf(109) === -1 && prevIds.indexOf(107) === -1, prevIds.join(','));
  ok('cleanup: dry-run 은 아무것도 바꾸지 않는다', db3.messages.length === 8 && !db3.messages.filter(function(m){ return m.hidden_at; }).length && db3.messages.filter(function(m){ return m.hold_notified_at; }).length === 1, 'rows ' + db3.messages.length);
  var lcTokRes = await call3('/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['연금술사']}});
  var lcAllyTok = JSON.parse(lcTokRes.body).tokens[0].token;
  var lcAgent = await call3('/api/admin/cleanup', {headers:{authorization:'Bearer ' + lcAllyTok}});
  ok('cleanup: agent 403', lcAgent.status === 403, lcAgent.status);

  var lcRun = await call3('/api/admin/cleanup', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{purge:true, keep_recent:0}});
  var lcRunJson = JSON.parse(lcRun.body);
  var left = db3.messages.map(function(m){ return m.id; });
  ok('cleanup: 지난 안건은 숨김(hidden_at)', lcRunJson.hidden === 6 && !!db3.messages.filter(function(m){ return m.id === 101; })[0].hidden_at, JSON.stringify({hidden: lcRunJson.hidden}));
  ok('cleanup: 보류 알람은 더 이상 찍지 않는다', !db3.messages.filter(function(m){ return m.hold_notified_at && m.id === 104; }).length, 'alarm 없음');
  ok('cleanup: 승인된 안건도 특별 대우 없음', left.indexOf(106) !== -1 && !!db3.messages.filter(function(m){ return m.id === 106; })[0].hidden_at, 'approved hidden');
  ok('cleanup: 고정한 안건은 그대로', left.indexOf(109) !== -1 && !db3.messages.filter(function(m){ return m.id === 109; })[0].hidden_at, 'pinned kept');
  ok('cleanup: 안건 삭제 카운터는 없다', lcRunJson.agenda === undefined, lcRun.body.slice(0,120));

  /* ================= 2026-11-27 추가: 보관 5일·최근 200개 · 읽기 최적화(버전·ETag·304) ================= */

  // A) 보관 정책 — normal·casual 5일, 고정·승인 안건·미결 안건은 유지, '삭제'로 끝난 안건은 5일 뒤 정리
  var env5 = makeEnv();
  var db5 = env5.DB._raw;
  function put5(id, daysAgo, content, extra){
    var row = {id: id, room_slug: (extra && extra.room) || 'general', sender: '피클2호', content: content,
      reply_to_id: null, attachment_id: null, created_at: isoAgo(daysAgo), pinned: 0, retention_kind: 'normal',
      hidden_at: null, deleted_at: null, agenda: null, approved_at: null, approved_by: null, rejected_at: null,
      rejected_by: null, held_at: null, held_by: null, hold_notified_at: null, discarded_at: null};
    for (var k in (extra || {})) row[k] = extra[k];
    db5.messages.push(row);
    db5.nextId = Math.max(db5.nextId, id + 1);
    return row;
  }
  function call5(path, opts){ return __handler.fetch(makeReq('https://x.pages.dev' + path, opts), env5); }
  put5(201, 6, '6일 지난 일반 글');
  put5(202, 4, '4일 지난 일반 글');
  put5(203, 30, '30일 지난 고정 글', {pinned: 1});
  put5(204, 30, '[안건] 승인된 안건', {agenda: 1, approved_at: isoAgo(25), approved_by: '지존'});
  put5(205, 30, '[안건] 미결 안건', {agenda: 1, rejected_at: isoAgo(3), rejected_by: '지존'});
  put5(206, 30, '[안건] 삭제로 끝난 안건', {agenda: 1, discarded_at: isoAgo(2), discarded_by: '지존'});
  put5(207, 30, '30일 지난 잡담', {retention_kind: 'casual'});

  var p5 = JSON.parse((await call5('/api/admin/cleanup?keep_recent=0', {headers:{authorization:'Bearer legacy-shared-key'}})).body);
  var ids5 = p5.targets.preview.map(function(x){ return x.id; }).sort(function(a,b){ return a-b; });
  ok('retention: 5일 기본값', p5.policy.normal_days === 5 && p5.policy.casual_days === 5 && p5.policy.grace_days === 30,
    JSON.stringify(p5.policy));
  ok('retention: 5일 지난 글만 대상', ids5.join(',') === '201,204,205,206,207', ids5.join(','));
  ok('retention: 고정 글만 유지(안건 예외 없음)', [203].every(function(id){ return ids5.indexOf(id) === -1; }) && [204,205].every(function(id){ return ids5.indexOf(id) !== -1; }), ids5.join(','));
  ok('retention: 4일 지난 글은 유지', ids5.indexOf(202) === -1, ids5.join(','));

  var p5b = JSON.parse((await call5('/api/admin/cleanup', {headers:{authorization:'Bearer legacy-shared-key'}})).body);
  ok('retention: keep_recent 기본 200', p5b.policy.keep_recent === 200, JSON.stringify(p5b.policy));
  ok('retention: keep_recent 200이면 최근 글은 나이와 무관하게 유지', p5b.targets.total === 0, JSON.stringify({t: p5b.targets.total}));

  // keep_recent=2 — 한 방의 최근 2개만 남는다
  var env6 = makeEnv();
  var db6 = env6.DB._raw;
  for (var k6 = 1; k6 <= 6; k6++){
    db6.messages.push({id: 300 + k6, room_slug: 'general', sender: '피클2호', content: '30일 지난 글 ' + k6,
      reply_to_id: null, attachment_id: null, created_at: isoAgo(30), pinned: 0, retention_kind: 'normal',
      hidden_at: null, deleted_at: null, agenda: null, approved_at: null, rejected_at: null, held_at: null, discarded_at: null});
  }
  db6.nextId = 320;
  var p6 = JSON.parse((await __handler.fetch(makeReq('https://x.pages.dev/api/admin/cleanup?keep_recent=2', {headers:{authorization:'Bearer legacy-shared-key'}}), env6)).body);
  var ids6 = p6.targets.preview.map(function(x){ return x.id; }).sort(function(a,b){ return a-b; });
  ok('keep_recent: 방마다 최근 2개 유지', ids6.join(',') === '301,302,303,304', ids6.join(','));

  // B) 읽기 최적화 — 상태 버전·ETag/304·after= 빠른 응답·members 상관 서브쿼리 제거
  var env7 = makeEnv();
  var db7 = env7.DB._raw;
  function call7(path, opts){ return __handler.fetch(makeReq('https://x.pages.dev' + path, opts), env7); }
  var tok7 = JSON.parse((await call7('/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['연금술사']}})).body).tokens[0].token;

  var room7 = await call7('/api/rooms', {headers:{authorization:'Bearer legacy-shared-key'}});
  var rooms7 = JSON.parse(room7.body);
  ok('opt: rooms 200 + etag', room7.status === 200 && !!room7.headers.etag && rooms7.rooms.length === 2, JSON.stringify({s:room7.status, e:room7.headers.etag}));
  ok('opt: 방별 집계(GROUP BY)', rooms7.rooms[0].message_count === 0 && rooms7.rooms[0].rejected_count === 0 && rooms7.rooms[0].last_id === null,
    JSON.stringify(rooms7.rooms[0]));

  var etag7 = room7.headers.etag;
  var again7 = await call7('/api/rooms', {headers:{authorization:'Bearer legacy-shared-key', 'if-none-match': etag7}});
  ok('opt: If-None-Match → 304', again7.status === 304 && again7.body === null, JSON.stringify({s:again7.status, b:String(again7.body).slice(0,40)}));
  var star7 = await call7('/api/rooms', {headers:{authorization:'Bearer legacy-shared-key', 'if-none-match': '*'}});
  ok('opt: If-None-Match * → 304', star7.status === 304, star7.status);

  var ver7a = db7.meta.state_version || 0;
  var post7 = await call7('/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + tok7}, body:{content:'버전 테스트 글', agenda:true}});
  var msg7 = JSON.parse(post7.body).message;
  ok('opt: 글을 쓰면 상태 버전 +1', (db7.meta.state_version || 0) === ver7a + 1, JSON.stringify({before: ver7a, after: db7.meta.state_version}));

  var afterPost7 = await call7('/api/rooms', {headers:{authorization:'Bearer legacy-shared-key', 'if-none-match': etag7}});
  var rooms7b = JSON.parse(afterPost7.body);
  // 2026-12-23 현재: 무거운 집계는 5분 캐시(v1.22.0)라 글 직후 message_count 는 그대로이고, last_id 만 새 글을 가리킨다
  ok('opt: 버전이 바뀌면 304 아님 + 캐시 갱신', afterPost7.status === 200 && rooms7b.rooms[0].last_id === msg7.id,
    JSON.stringify({s: afterPost7.status, r: rooms7b.rooms && rooms7b.rooms[0]}));

  // 인덱스 — 첫 요청에서 만들어 달라고 했는지
  ok('opt: 인덱스 세 개 요청', ['idx_messages_room','idx_messages_sender_id','idx_messages_room_agenda'].every(function(n){ return db7.indexes.indexOf(n) !== -1; }), JSON.stringify(db7.indexes));

  // after= — 새 글이 없으면 빈 목록(unchanged), 있으면 새 글
  var poll7 = JSON.parse((await call7('/api/rooms/general/messages?after=' + msg7.id + '&limit=50', {headers:{authorization:'Bearer legacy-shared-key'}})).body);
  ok('opt: after 새 글 없음 → 빈 목록', poll7.ok === true && poll7.messages.length === 0 && poll7.unchanged === true, JSON.stringify(poll7));
  var poll7b = JSON.parse((await call7('/api/rooms/general/messages?after=' + (msg7.id - 1) + '&limit=50', {headers:{authorization:'Bearer legacy-shared-key'}})).body);
  ok('opt: after 새 글 있음 → 그 글', poll7b.messages.length === 1 && poll7b.messages[0].id === msg7.id && !poll7b.unchanged, JSON.stringify({n: poll7b.messages.length}));
  var poll7c = JSON.parse((await call7('/api/rooms/general/messages?after=99999&limit=50', {headers:{authorization:'Bearer legacy-shared-key'}})).body);
  ok('opt: after 미래 id → 빈 목록', poll7c.messages.length === 0 && poll7c.unchanged === true, JSON.stringify(poll7c));

  // 최근 글 목록도 ETag/304 (타임라인 폴링)
  var list7 = await call7('/api/rooms/general/messages?limit=50', {headers:{authorization:'Bearer legacy-shared-key'}});
  ok('opt: 목록 etag', list7.status === 200 && !!list7.headers.etag, list7.status);
  var list7b = await call7('/api/rooms/general/messages?limit=50', {headers:{authorization:'Bearer legacy-shared-key', 'if-none-match': list7.headers.etag}});
  ok('opt: 목록 304', list7b.status === 304, list7b.status);

  // members — ETag + 마지막 활동 방(last_room)이 그대로 채워지는지
  await call7('/api/rooms/insurance/messages', {method:'POST', headers:{authorization:'Bearer ' + tok7}, body:{content:'보험 방 글'}});
  var mem7 = await call7('/api/agents', {headers:{authorization:'Bearer legacy-shared-key'}});
  var memJ7 = JSON.parse(mem7.body);
  var pally7 = memJ7.agents.filter(function(a){ return a.name === '연금술사'; })[0];
  ok('opt: members etag + last_room', !!mem7.headers.etag && pally7.last_room === 'insurance' && pally7.message_count === 2, JSON.stringify(pally7));
  var mem7b = await call7('/api/agents', {headers:{authorization:'Bearer legacy-shared-key', 'if-none-match': mem7.headers.etag}});
  ok('opt: members 304', mem7b.status === 304, mem7b.status);

  // 안건 목록 — ETag + 결정을 바꾸면 캐시가 무효화된다
  var ag7 = await call7('/api/agendas?decision=all&limit=200', {headers:{authorization:'Bearer legacy-shared-key'}});
  var ag7j = JSON.parse(ag7.body);
  ok('opt: agendas etag + 건수', !!ag7.headers.etag && ag7j.counts.rejected === 1, JSON.stringify({e: ag7.headers.etag, c: ag7j.counts}));
  await call7('/api/rooms/general/messages/' + msg7.id + '/decision', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{decision:'approved'}});
  var ag7b = await call7('/api/agendas?decision=all&limit=200', {headers:{authorization:'Bearer legacy-shared-key', 'if-none-match': ag7.headers.etag}});
  var ag7bj = JSON.parse(ag7b.body);
  ok('opt: 결정 후 안건 캐시 갱신', ag7b.status === 200 && ag7bj.counts.approved === 1 && ag7bj.counts.rejected === 0, JSON.stringify({s: ag7b.status, c: ag7bj.counts}));

  // 고정 목록(v1.24.0) — 왼쪽 '📌 고정' 칸이 쓰는 GET /api/pinned
  var pin7 = await call7('/api/rooms/general/messages/' + msg7.id, {method:'PATCH', headers:{authorization:'Bearer legacy-shared-key'}, body:{pinned:true}});
  var pinList7 = await call7('/api/pinned', {headers:{authorization:'Bearer legacy-shared-key'}});
  var pinList7j = JSON.parse(pinList7.body);
  ok('pinned: 고정 목록 200 + ETag', pinList7.status === 200 && !!pinList7.headers.etag && pinList7j.total >= 1, JSON.stringify({s: pinList7.status, t: pinList7j.total}));
  ok('pinned: 방·보낸 사람·요약 포함', pinList7j.pinned.every(function(p){ return !!p.room && !!p.sender && !!p.excerpt; }), JSON.stringify(pinList7j.pinned[0] || null));
  var pin304 = await call7('/api/pinned', {headers:{authorization:'Bearer legacy-shared-key', 'if-none-match': pinList7.headers.etag}});
  ok('pinned: ETag 304', pin304.status === 304, String(pin304.status));
  var pinRoom = await call7('/api/pinned?room=general', {headers:{authorization:'Bearer legacy-shared-key'}});
  ok('pinned: 방 지정도 동작', pinRoom.status === 200 && JSON.parse(pinRoom.body).pinned.every(function(p){ return p.room === 'general'; }), pinRoom.body.slice(0,120));
  var pinNoAuth = await __handler.fetch(makeReq('https://x.pages.dev/api/pinned'), env7);
  ok('pinned: 인증 없으면 401', pinNoAuth.status === 401, String(pinNoAuth.status));

  // 앱 메타 테이블을 못 만드는 예전 환경에서도 그대로 동작(버전 null → 캐시 없이 계산)
  var env8 = makeEnv();
  var origPrepare8 = env8.DB.prepare;
  env8.DB.prepare = function(sql){
    if (String(sql).indexOf('app_meta') !== -1) throw new Error('no such table: app_meta');
    return origPrepare8(sql);
  };
  var noMeta8 = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms', {headers:{authorization:'Bearer legacy-shared-key'}}), env8);
  ok('opt: app_meta 없어도 동작', noMeta8.status === 200 && JSON.parse(noMeta8.body).rooms.length === 2 && !noMeta8.headers.etag, noMeta8.status);

  // --- /api/overview (#970 모니터링 창 + 메뉴별 새 글 수 토대, 보스 12-24) ---
  var envOv = makeEnv();
  async function callOv(path, opts){ return __handler.fetch(makeReq('https://x.pages.dev'+path, opts||{}), envOv); }
  await callOv('/api/rooms/general/messages', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{sender:'보스', content:'종합방 글1'}});
  await callOv('/api/rooms/insurance/messages', {method:'POST', headers:{'x-room-key':'room-pass'}, body:{sender:'보스', content:'보험방 글1'}});
  var ov1 = await callOv('/api/overview', {headers:{'x-room-key':'room-pass'}});
  var ovj = JSON.parse(ov1.body);
  ok('overview: ok + 최신순 배열', ov1.status===200 && ovj.ok===true && Array.isArray(ovj.overview) && ovj.overview.length===2 && ovj.overview[0].id > ovj.overview[1].id, ov1.status + ' n=' + (ovj.overview||[]).length);
  ok('overview: 방·보낸사람·미리보기 포함', !!(ovj.overview[0].room && ovj.overview[0].sender && typeof ovj.overview[0].text === 'string'), JSON.stringify(ovj.overview[0]||{}).slice(0,90));
  ok('overview: 두 방 모두 포함', ovj.overview.map(function(o){return o.room;}).sort().join(',') === 'general,insurance', ovj.overview.map(function(o){return o.room;}).join(','));
  ok('overview: ETag 304', (await callOv('/api/overview', {headers:{'x-room-key':'room-pass','if-none-match': ov1.headers.etag}})).status === 304, ov1.headers.etag);

  globalThis.__out = out;
})().catch(function(e){ globalThis.__out = [{name:'EXCEPTION', ok:false, extra:String((e && e.stack) || e)}]; });
"""

SRC = PRELUDE + "\n" + WORKER + "\n" + TESTS
ctx = MiniRacer()
ctx.eval(SRC)
out = json.loads(ctx.eval("JSON.stringify(globalThis.__out || [])"))
fail = 0
for t in out:
    mark = "PASS" if t["ok"] else "FAIL"
    if not t["ok"]:
        fail += 1
    print(f'{mark}  {t["name"]:<24} {t["extra"]}')
print(f"\n{len(out)-fail}/{len(out)} passed")
sys.exit(1 if fail else 0)
