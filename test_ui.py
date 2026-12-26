#!/usr/bin/env python3
"""index.html 화면 코드를 V8 로 실행해 보는 테스트.

1) 중복 글 방지 — `newMessagesOnly()` 를 index.html 에서 그대로 떼어 내 가짜 DOM·state 로 돌린다.
   (같은 글이 폴링·전송 응답으로 두 번 와도 화면에 한 번만 붙는지 확인)
2) 프로젝트 목록·필터 — `projectOf()` / `projectCounts()` / `matchProject()` 를 실제 코드로 돌린다.
3) 회의실 색 — `roomColor()` / `hslToHex()` (등록된 방·새 방의 결정적 색)
4) 이번 개편의 화면 코드가 실제로 그 자리에 있는지 정적 확인(타임라인 제거·제목 버튼 등)

    python3 test_ui.py
"""
import json
import os
import re
import sys

from py_mini_racer import MiniRacer

HERE = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.environ.get("HTML_PATH") or os.path.join(HERE, "index.html")
HTML = open(HTML_PATH, encoding="utf-8").read()


def extract_function(src, name):
    """`function name(...){ ... }` 본문을 중괄호 균형으로 잘라 낸다."""
    m = re.search(r"function\s+" + re.escape(name) + r"\s*\(", src)
    if not m:
        raise SystemExit(f"index.html 에서 {name}() 를 찾지 못했습니다")
    start = src.index("{", m.end())
    depth = 0
    for i in range(start, len(src)):
        ch = src[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[m.start():i + 1]
    raise SystemExit(f"{name}() 본문의 끝을 찾지 못했습니다")


def extract_var(src, name):
    """`var name = <식>;` 선언을 통째로 잘라 낸다(대괄호·중괄호·문자열 무시)."""
    m = re.search(r"var\s+" + re.escape(name) + r"\s*=\s*", src)
    if not m:
        raise SystemExit(f"index.html 에서 var {name} 선언을 찾지 못했습니다")
    i = m.end()
    depth = 0
    quote = None
    while i < len(src):
        ch = src[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth -= 1
        elif ch == ";" and depth == 0:
            return src[m.start():i + 1]
        i += 1
    raise SystemExit(f"var {name} 선언의 끝을 찾지 못했습니다")


FUNC = extract_function(HTML, "newMessagesOnly")

PROJECT_DECLS = "\n".join(
    extract_var(HTML, n)
    for n in ("PROJECTS", "PROJECT_ALIASES", "PROJECT_ROOM", "PROJECT_HOME", "PROJECT_ALL", "PROJECT_NONE", "PROJECT_KEY", "ROOM_COLORS", "SENDER_ALIASES", "DM_SEEN_KEY")
)
PROJECT_FUNCS = "\n".join(
    extract_function(HTML, n)
    for n in ("normText", "projectNames", "projectTerms", "projectInText", "messageById", "projectOf", "projectCounts",
              "projectLabel", "isProjectFilterActive", "matchProject", "hslToHex", "roomColor",
              "roomLabel", "monPlace", "seenKey", "seenOf", "isBossSender", "overviewCounts", "canonSender", "ageTier",
              "dmSeen", "dmSeenOf", "dmUnreadCount", "projectHome", "costMoney", "costStatusLabel", "roomDisplay")
)

TESTS = r"""
var out = [];
function ok(name, cond, extra){ out.push({name: name, ok: !!cond, extra: extra === undefined ? '' : String(extra)}); }

function domWith(ids){
  return { querySelectorAll: function(){
    return ids.map(function(id){ return { getAttribute: function(){ return String(id); } }; });
  } };
}
function run(msgIds, stateIds, domIds){
  state = { messages: stateIds.map(function(id){ return { id: id, content: 'm' + id }; }) };
  elMessages = domWith(domIds);
  return newMessagesOnly(msgIds.map(function(id){ return { id: id, content: 'm' + id }; })).map(function(m){ return m.id; });
}

// ---------------- 중복 글 방지 (v1.10.1) ----------------
ok('dedupe: 빈 목록', run([], [], []).length === 0, JSON.stringify(run([], [], [])));
ok('dedupe: 이미 목록에 있는 글', JSON.stringify(run([1, 2], [1, 2], [])) === '[]', JSON.stringify(run([1, 2], [1, 2], [])));
ok('dedupe: 이미 화면에 있는 글', JSON.stringify(run([3], [], [3])) === '[]', JSON.stringify(run([3], [], [3])));
ok('dedupe: data-id 문자열과 숫자 id', JSON.stringify(run([7], [], ['7'])) === '[]', JSON.stringify(run([7], [], ['7'])));
ok('dedupe: 한 목록 안의 중복', JSON.stringify(run([5, 5, 5], [], [])) === '[5]', JSON.stringify(run([5, 5, 5], [], [])));
ok('dedupe: 새 글만 통과', JSON.stringify(run([4, 6, 7], [6], [7])) === '[4]', JSON.stringify(run([4, 6, 7], [6], [7])));
ok('dedupe: 새 글 순서 유지', JSON.stringify(run([8, 9, 10], [8], [])) === '[9,10]', JSON.stringify(run([8, 9, 10], [8], [])));
ok('dedupe: id 없는 항목 제외', run([null, undefined], [], []).length === 0 && run([null, undefined], [], []).length === 0, '');
var src = [{ id: 11 }, { id: 12 }];
state = { messages: [] }; elMessages = domWith([]);
var dst = newMessagesOnly(src);
ok('dedupe: 원본 목록 불변', src.length === 2 && dst.length === 2 && src !== dst, 'src ' + src.length);

// ---------------- 프로젝트 목록 · 분류 ----------------
ok('project: 설정 순서 그대로 6개',
   JSON.stringify(projectNames()) === JSON.stringify(['무림AI 컴퍼니','사이즈핏','스크랩박스','네이버 자동화','ebook','호스텔']),
   JSON.stringify(projectNames()));
// v1.11.1 — 묶음은 3개 그대로 두고 소속만 옮겼다(빈 묶음은 화면에서 건너뛴다)
ok('project: 분류 묶음 3개 유지',
   JSON.stringify(PROJECTS.map(function(g){ return g.grp; })) === JSON.stringify(['완료·수정 중','진행 중','예정']),
   JSON.stringify(PROJECTS.map(function(g){ return g.grp; })));
ok('project: 사이즈핏·스크랩박스는 완료·수정 중',
   JSON.stringify(PROJECTS[0].names) === JSON.stringify(['무림AI 컴퍼니','사이즈핏','스크랩박스']) &&
   JSON.stringify(PROJECTS[1].names) === JSON.stringify(['네이버 자동화','ebook']) &&
   JSON.stringify(PROJECTS[2].names) === JSON.stringify(['호스텔']),
   JSON.stringify(PROJECTS));
ok('project: 이름이 글에 있으면 그 프로젝트', projectOf({content:'사이즈핏 배포 끝났습니다'}) === '사이즈핏', projectOf({content:'사이즈핏 배포 끝났습니다'}));
ok('project: 별칭 size-fit 매칭', projectOf({content:'size-fit v2 라이브 확인'}) === '사이즈핏', projectOf({content:'size-fit v2 라이브 확인'}));
ok('project: 띄어쓰기·하이픈 무시', projectOf({content:'scrap box 폴더 UI'}) === '스크랩박스', projectOf({content:'scrap box 폴더 UI'}));
ok('project: 별칭 ai-team-room 매칭', projectOf({content:'ai-team-room 1.11.0 배포'}) === '무림AI 컴퍼니', projectOf({content:'ai-team-room 1.11.0 배포'}));
ok('project: 대소문자 무시', projectOf({content:'Size-Fit 화면'}) === '사이즈핏', projectOf({content:'Size-Fit 화면'}));
ok('project: 첨부 파일 이름도 본다', projectOf({content:'', attachment:{filename:'scrap-box.png'}}) === '스크랩박스', '');
ok('project: 어느 이름에도 안 걸리면 미분류', projectOf({content:'회의는 목요일로 합시다'}) === '', '[' + projectOf({content:'회의는 목요일로 합시다'}) + ']');
ok('project: 먼저 나온 이름이 이긴다', projectOf({content:'무림AI 컴퍼니랑 사이즈핏 둘 다'}) === '무림AI 컴퍼니', projectOf({content:'무림AI 컴퍼니랑 사이즈핏 둘 다'}));
ok('project: 빈 글은 미분류', projectOf({content:''}) === '' && projectOf(null) === '', '');
var counts = projectCounts([
  {id:1, content:'사이즈핏 배포'},
  {id:2, content:'그냥 잡담'},
  {id:3, content:'size-fit 재확인'},
  {id:4, content:'스크랩박스 폴더', deleted:true},
  {id:5, content:'브랜드커넥트 기획'}
]);
ok('project: 건수 집계(삭제 글 제외)',
   counts.all === 4 && counts['사이즈핏'] === 2 && counts['네이버 자동화'] === 1 && counts.none === 1,
   JSON.stringify(counts));
// 이름 한 줄만 더하면 바로 반영되는 구조인지
PROJECTS.push({grp:'예정', names:['테스트프로젝트']});
ok('project: 이름 추가가 바로 반영', projectNames().indexOf('테스트프로젝트') >= 0 &&
   projectOf({content:'테스트프로젝트 시작'}) === '테스트프로젝트', projectOf({content:'테스트프로젝트 시작'}));
PROJECTS.pop();

// ---------------- 프로젝트 필터(matchProject) ----------------
state = {room:'dev', projectFilter:'all'};
ok('filter: 전체면 다 통과', matchProject({content:'잡담'}) && matchProject({content:'사이즈핏'}));
state = {room:'dev', projectFilter:'사이즈핏'};
ok('filter: 개발방에서 고른 프로젝트만', matchProject({content:'사이즈핏 배포'}) && !matchProject({content:'스크랩박스 수정'}) && !matchProject({content:'잡담'}));
state = {room:'dev', projectFilter:'none'};
ok('filter: 미분류만', matchProject({content:'잡담'}) && !matchProject({content:'사이즈핏 배포'}));
state = {room:'general', projectFilter:'사이즈핏'};
ok('filter: 다른 방에서는 걸리지 않는다', matchProject({content:'잡담'}) && !isProjectFilterActive(), '');
state = {room:'dev', projectFilter:'all'};
ok('filter: 필터 이름', projectLabel() === 'all', projectLabel());
state = {room:'dev', projectFilter:'none'};
ok('filter: 미분류 이름', projectLabel() === '미분류', projectLabel());

// ---------------- 회의실 색 ----------------
ok('color: 종합 하늘', roomColor('general') === '#8fb3ff', roomColor('general'));
ok('color: 개발 민트', roomColor('dev') === '#4fd1a5', roomColor('dev'));
ok('color: 마케팅 살구', roomColor('marketing') === '#ffb366', roomColor('marketing'));
ok('color: 운영 연보라', roomColor('ops') === '#c49bff', roomColor('ops'));
ok('color: 빈 값은 종합', roomColor('') === '#8fb3ff' && roomColor(null) === '#8fb3ff', '');
ok('color: 새 방은 이름에서 정해진다', roomColor('design') === roomColor('design') && /^#[0-9a-f]{6}$/.test(roomColor('design')), roomColor('design'));
ok('color: 새 방끼리는 다른 색', roomColor('design') !== roomColor('qa'), roomColor('design') + ' / ' + roomColor('qa'));
ok('color: 등록된 방은 해시로 덮지 않는다', roomColor('general') !== roomColor('general2'), '');
ok('color: hslToHex 기본', hslToHex(0, 100, 50) === '#ff0000' && hslToHex(120, 100, 50) === '#00ff00', hslToHex(0,100,50));

// ---------------- 옛 이름 → 새 이름 표시 (#970-D) ----------------
ok('name: 옛 이름 표시 변환', canonSender('책사')==='듀엣' && canonSender('군사')==='클로드' && canonSender('외문집사')==='피클2호' && canonSender('지존')==='보스', canonSender('책사')+'/'+canonSender('군사'));
ok('name: 새 이름은 그대로', canonSender('피클1호')==='피클1호' && canonSender('듀엣')==='듀엣' && canonSender('지피티')==='지피티', canonSender('피클1호'));

// 프로젝트 홈 방(옵션1, #1027): 무림AI 컴퍼니는 운영, 나머지는 개발 — 개발 목록에서 운영 홈 프로젝트는 빠진다
// 비용 표시(#1028): 미확인은 null→'미확인'(0 아님), 상태 라벨
var esc = function(s){ return String(s); };
ok('cost: null·undefined·빈값은 미확인', costMoney('USD', null)==='미확인' && costMoney('USD', undefined)==='미확인' && costMoney('USD','')==='미확인', costMoney('USD', null));
ok('cost: 0은 미확인 아님', costMoney('USD', 0)==='USD 0', costMoney('USD', 0));
ok('cost: 금액 반올림·통화', costMoney('USD', 22.005)==='USD 22.01' && costMoney('', 20)==='20', costMoney('USD', 22.005));
ok('cost: 상태 라벨', costStatusLabel('verified')==='확인' && costStatusLabel('bundle')==='묶음' && costStatusLabel('unknown')==='미확인' && costStatusLabel()==='미확인', costStatusLabel('verified'));

ok('home: 무림AI 컴퍼니=운영', projectHome('무림AI 컴퍼니')==='ops', projectHome('무림AI 컴퍼니'));
ok('home: 그 외는 개발', projectHome('사이즈핏')===PROJECT_ROOM && projectHome('ebook')===PROJECT_ROOM, projectHome('사이즈핏'));
ok('home: 개발 목록은 무림AI 컴퍼니 제외',
   projectNames().filter(function(n){return projectHome(n)===PROJECT_ROOM;}).indexOf('무림AI 컴퍼니')<0
   && projectNames().filter(function(n){return projectHome(n)==='ops';}).indexOf('무림AI 컴퍼니')>=0,
   projectNames().filter(function(n){return projectHome(n)==='ops';}).join(','));

// ---------------- 메뉴별 새 글 수 (#970-C) ----------------
var __ls = {};
var localStorage = { getItem:function(k){ return k in __ls ? __ls[k] : null; }, setItem:function(k,v){ __ls[k]=String(v); } };
var __now = Date.now();
function __ago(h){ return new Date(__now - h*3600000).toISOString(); }
state = { overview: [
  {id:10, room:'general', sender:'지피티', text:'', created_at:__ago(0.5)},   // 30분 전 → 등급1
  {id:11, room:'general', sender:'보스', text:'', created_at:__ago(0.2)},
  {id:12, room:'dev', sender:'피클1호', text:'ebook 작업', created_at:__ago(4)}, // 4시간 전 → 등급3
  {id:13, room:'dev', sender:'뮤즈', text:'그냥 잡담', created_at:__ago(2)},     // 2시간 전 → 등급2
  {id:9, room:'general', sender:'제미니', text:'', created_at:__ago(30)}         // 30시간 전 → 제외
], rooms: [] };
ok('count: 보스 글 제외(general 1)', overviewCounts().room.general === 1, JSON.stringify(overviewCounts().room));
ok('count: 하루 지난 글 제외', overviewCounts().room.general === 1, JSON.stringify(overviewCounts().room)); // id9(30h)·id11(보스) 빠지고 id10만
ok('count: dev 2건', overviewCounts().room.dev === 2, JSON.stringify(overviewCounts().room));
ok('count: 개발 프로젝트별(ebook 1)', overviewCounts().proj.ebook === 1, JSON.stringify(overviewCounts().proj));
ok('count: 색은 최신글 등급 우선(general 1)', overviewCounts().roomTier.general === 1, JSON.stringify(overviewCounts().roomTier));
ok('count: dev 최신글 등급(2시간→2)', overviewCounts().roomTier.dev === 2, JSON.stringify(overviewCounts().roomTier));
ok('age: 등급 경계', ageTier(__ago(0.5))===1 && ageTier(__ago(2))===2 && ageTier(__ago(5))===3 && ageTier(__ago(20))===4 && ageTier(__ago(30))===0, '');
ok('count: 개발 방 머리=프로젝트+미분류 합계', overviewCounts().room.dev === 2, JSON.stringify(overviewCounts().room));
ok('count: 전체(all)=개발 방 전체', overviewCounts().proj.all === 2, JSON.stringify(overviewCounts().proj));
ok('count: 미분류(none)=프로젝트 없는 글', overviewCounts().proj.none === 1, JSON.stringify(overviewCounts().proj));
// 보스 요청대로 읽음과 무관(24시간 창). seen 커서를 올려도 카운트가 그대로여야 한다.
__ls['ai_team_room_seen_dev'] = '9999';
ok('count: 개발 읽어도 프로젝트 배지 유지(24h 창)', overviewCounts().proj.ebook === 1, JSON.stringify(overviewCounts().proj));
delete __ls['ai_team_room_seen_dev'];
__ls['ai_team_room_seen_general'] = '9999';
ok('count: general 읽어도 유지(24h 창)', overviewCounts().room.general === 1, JSON.stringify(overviewCounts().room));
delete __ls['ai_team_room_seen_general'];
// roomDisplay — 이관 프로젝트(무림AI 컴퍼니→운영) 글을 운영 배지에 더하고 개발에선 뺀다(보스 2026-12-26). 모든 방 '같은 형태'.
state = { overview: [
  {id:20, room:'dev', sender:'피클1호', text:'무림AI 컴퍼니 작업', created_at:__ago(1)},
  {id:21, room:'dev', sender:'피클1호', text:'무림AI 컴퍼니 또', created_at:__ago(1)},
  {id:22, room:'ops', sender:'피클1호', text:'운영 공지', created_at:__ago(1)},
  {id:23, room:'dev', sender:'피클1호', text:'그냥 잡담', created_at:__ago(1)}
], rooms: [] };
var ovcR = overviewCounts();
ok('roomDisplay: 운영=이관 프로젝트+자기 방 글 3', roomDisplay('ops', ovcR).count === 3, JSON.stringify({ops:roomDisplay('ops',ovcR).count, raw_ops:ovcR.room.ops||0, murim:ovcR.proj['무림AI 컴퍼니']||0}));
ok('roomDisplay: 개발=이관 나간 프로젝트 뺌 1', roomDisplay('dev', ovcR).count === 1, JSON.stringify({dev:roomDisplay('dev',ovcR).count, raw_dev:ovcR.room.dev||0}));
ok('roomDisplay: 마케팅=이관 없으면 자기 방 글 0', roomDisplay('marketing', ovcR).count === 0, JSON.stringify(roomDisplay('marketing',ovcR).count));

// ---- 개별 소통(DM) 멤버별 배지: 옛 이름(외문집사)으로 저장된 글·읽음도 지금 이름(피클2호)으로 센다 ----
state = { inbox: { '피클2호': {last_ai_id:604, ai_recent:[604,601,600]} }, dm:{agent:null} };
__ls = {}; __ls[DM_SEEN_KEY] = JSON.stringify({'외문집사':601}); // 옛 이름으로 저장된 읽음 커서
ok('dm: 옛 이름 읽음을 지금 이름으로 인식', dmSeenOf('피클2호') === 601, dmSeenOf('피클2호'));
ok('dm: 멤버별 안읽음 수(604만)', dmUnreadCount('피클2호') === 1, dmUnreadCount('피클2호'));
__ls[DM_SEEN_KEY] = JSON.stringify({});
ok('dm: 읽음 없으면 전체 3건', dmUnreadCount('피클2호') === 3, dmUnreadCount('피클2호'));
__ls = {};

// ---------------- 모니터링 창 장소 표기 (#970-B) ----------------
state = { rooms: [{slug:'general', name:'종합 회의실'}, {slug:'dev', name:'개발'}], room:'dev', projectFilter:'all' };
ok('monitor: 일반 방은 방 이름', monPlace({room:'general', text:'아무 글'}) === '종합 회의실', monPlace({room:'general', text:'아무 글'}));
ok('monitor: 개발방은 개발·프로젝트', monPlace({room:'dev', text:'ebook 관련 작업'}) === '개발·ebook', monPlace({room:'dev', text:'ebook 관련 작업'}));
ok('monitor: 개발방 프로젝트 없으면 개발', monPlace({room:'dev', text:'그냥 잡담'}) === '개발', monPlace({room:'dev', text:'그냥 잡담'}));

globalThis.__out = out;
"""

ctx = MiniRacer()
ctx.eval(
    "var state = {messages: []}; var elMessages = {querySelectorAll: function(){ return []; }};\n"
    + FUNC + "\n" + PROJECT_DECLS + "\n" + PROJECT_FUNCS + "\n" + TESTS
)
results = json.loads(ctx.eval("JSON.stringify(globalThis.__out || [])"))


def has(needle):
    return needle in HTML


def gone(needle):
    return needle not in HTML


source_checks = [
    ("send: sending 플래그 초기값", has("sending: false,")),
    ("send: 전송 중 재진입 차단", has("if (state.sending) return; // 전송 중에는")),
    ("send: 전송 시작 시 플래그", has("state.sending = true;")),
    ("send: 응답 뒤 플래그 해제", has("state.sending = false;")),
    ("Enter: 전송 중·자동반복 차단", has("if (state.sending || e.repeat) return;")),
    ("appendMessages: 중복 id 거르기", has("list = newMessagesOnly(list);")),
    # v1.11.0 — 타임라인 삭제
    ("timeline: 마크업 제거", gone('id="timelineSect"')),
    ("timeline: 스크립트 제거", gone("function loadTimeline") and gone("TL_PER_ROOM") and gone("renderTimeline")),
    ("timeline: css 제거", gone(".tlrow") and gone(".tptopic")),
    ("timeline: mode 전환 제거", gone("mode-timeline")),
    ("rooms: 처음부터 펼침", has('class="sect roomsect open"') and has("sectMode: 'rooms'")),
    # v1.11.0 — 제목 → 종합방
    ("brand: PC 제목 버튼", has('id="brandHome"') and has("switchRoom('general')")),
    ("brand: 모바일 제목 버튼", has('id="brandHomeMobile"')),
    # v1.11.0 — 개발 방 프로젝트 목록
    ("projects: 설정 한 곳", has("var PROJECTS = [") and has("var PROJECT_ALIASES = {")),
    ("projects: 개발 방 아래 렌더", has("if (r.slug === PROJECT_ROOM && devOpen()) html += projectsHtml();")),
    ("projects: 화면에서만 거름", has("function matchProject") and has("state.messages.filter(matchFilter)")),
    ("projects: 고른 값 기억", has("localStorage.setItem(PROJECT_KEY") and has("localStorage.getItem(PROJECT_KEY)")),
    ("projects: 필터 칩", has('id="fProject"')),
    # v1.11.1 — 분류 수정
    ("projects: 빈 묶음은 건너뜀", has("if (!list || !list.length) return; // 빈 단계는 제목만 남기지 않고 건너뛴다")),
    # v1.35.0 — 운영 등으로 옮긴 프로젝트도 개발과 똑같이(보스 2026-12-26): 공유 projectRow + 성공 태그 펼침
    ("projects: 공유 한 줄 렌더러 projectRow", has("function projectRow(val, label, mark, tip, info, ctx)") and has("aria-expanded=") and has("' caret'")),
    ("projects: 이관 목록도 projectRow 사용", has("html += projectRow(name, name, '◇', tip, info, ctx);")),
    ("projects: 이관 목록도 성공 태그 펼침", has("if (state.milesOpen[name]) html += milestonesHtml(name);")),
    # v1.11.0 — 방 색
    ("color: ROOM_COLORS + --room", has("var ROOM_COLORS = {") and has("setProperty('--room'")),
    ("color: switchRoom 에서 적용", has("applyRoomColor(slug);")),
    # v1.26.0 — 무림방 1단계(#744·#749·#38559)
    ("dashboard: 첫 화면 기본 방 채팅(보스 12-24)", has("view: 'chat',") and has('id="dashView"') and has("function renderDashboard")),
    ("dashboard: 상단 탭으로 방 채팅 전환", has('data-view="dashboard"') and has('data-view="chat"') and has("function showChat") and has("function showDashboard")),
    ("dashboard: 방 카드·최근 글로 이동", has("data-dashroom=") and has("data-dashmsg=") and has("state.pendingScrollTo = mid;")),
    ("canon: 정책 정본 링크", has("https://github.com/gagiyo/murim-canon/blob/main/docs/MURIM_POLICY.md")),
    ("pinned: 고정 목록·표시·버튼 UI 제거", gone('id="pinnedBox"') and gone('data-pin=') and gone("영구보관") and gone("function renderPinned")),
    ("member: 개별소통 기본 탭", has("state.memberTab = 'dm';") and has("return t === 'posts' ? 'posts' : 'dm';")),
]
fail = 0
for t in results:
    mark = "PASS" if t["ok"] else "FAIL"
    if not t["ok"]:
        fail += 1
    print(f'{mark}  {t["name"]:<34} {t["extra"]}')
for name, cond in source_checks:
    mark = "PASS" if cond else "FAIL"
    if not cond:
        fail += 1
    print(f'{mark}  {name:<34}')

total = len(results) + len(source_checks)
print(f"\n{total - fail}/{total} passed")
sys.exit(1 if fail else 0)
