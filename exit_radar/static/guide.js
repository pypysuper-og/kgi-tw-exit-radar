'use strict';

const DeskGuide = (() => {
  const modeNames = {paper:'本機模擬演練', hybrid:'真實部位・模擬出場', broker:'實單模式'};
  const percent = n => n == null ? '未載入' : Number((Number(n)*100).toFixed(6))+'%';
  const time = t => String(t || '').replace(/^(\d\d:\d\d):00$/, '$1') || '未載入';
  const money = n => Number(n).toLocaleString('zh-TW',{minimumFractionDigits:2,maximumFractionDigits:2});
  const modeLabel = b => b.read_only && b.startup_mode !== 'hybrid' ? '唯讀驗證' : modeNames[b.startup_mode] || '尚未選擇模式';

  function clockInfo(c) {
    if (!c) return {short:'', detail:'連接即時行情才會自動校時。離線演練和紀錄回看使用各自的資料時間。'};
    const offset = c.correction_seconds == null ? '' :
      (c.correction_seconds >= 0 ? '+' : '−') + Math.abs(c.correction_seconds).toFixed(3)+' 秒';
    const issues = {unavailable:'可用時間源不足', disagreement:'時間源比對結果不一致',
      out_of_range:'時差超過可自動校正的 60 秒', expired:'上次校時已過期'};
    if (c.state === 'checking') return {short:'校時中',detail:'正在比對公開時間源，完成前先使用電腦時間。'};
    if (c.state === 'synced' || c.state === 'holdover') {
      const held = c.state === 'holdover';
      return {short:(held ? '沿用校時 ' : '已校時 ')+offset,
        detail:(held ? (issues[c.issue] || '本次校時未成功')+'，沿用上次結果。' : '')+
          '程式時間相對電腦時間 '+offset+'，上次由 '+c.sources+' 個時間源確認。'+
          (held ? '上次成功校時超過 2 小時就改用電腦時間。' : '電腦自行校時後，差值會跟著變化。')};
    }
    return {short:'使用電腦時間',detail:(issues[c.state] || issues[c.issue] || '尚未取得校時結果')+
      '，暫用電腦時間。若行情持續異常，請確認電腦日期、時間與網路連線。'};
  }

  // Each topic is a short answer, a list of situations and a worked example.
  function topics(state = {}) {
    const b = state.broker || {}, cfg = state.config || {}, schedule = state.effective_schedule || {};
    const hybrid = b.startup_mode === 'hybrid', paper = b.startup_mode === 'paper';
    const loaded = state.run_id && (paper || b.settings_book_ready) &&
      (paper ? ['paper','offline'].includes(state.mode) : state.mode === b.startup_mode);
    const cutoff = loaded ? time(cfg.cool) : '最後進場時間';
    const force = loaded ? time(schedule.force || cfg.force) : '尾盤出場時間';
    const seconds = loaded ? cfg.exit_reprice_seconds+' 秒' : '設定的秒數';
    const guard = loaded ? cfg.limit_guard_ticks+' 檔' : '設定檔數';
    const sweep = loaded ? cfg.sweep_ticks+' 檔' : '預設 3 檔';
    const mode = modeLabel(b);
    const example = loaded && state.target_example;
    const bookNote = !loaded ? '選定模式並載入帳本後，這裡會顯示已儲存的數值。' :
      hybrid ? '儲存後用於目前帳本的後續判斷。已記錄的模擬出場保留。' :
      '時間與重掛秒數可各自存入目前帳本。其他參數要確認建立新帳本才套用，原帳本與未完成紀錄會保留。';
    return [
      {id:'modes', title:'三種模式與部位', heading:'哪些操作會送到券商？',
        lead:'目前為「'+mode+'」。一次只使用一種模式。要切換模式，請結束程式後重新開啟。',
        rows:[
          ['本機模擬演練','自己下單或指定價格建立模擬部位。即使登入讀取即時行情，委託、成交和部位都留在本機。'],
          ['真實部位・模擬出場','依選定帳號的當日成交監控。觸發時只記錄一次模擬出場訊號，不會送單、撤單或改變券商庫存。'],
          ['實單模式','依當日成交建立部位。自動監控啟用且通過檢查後，會向券商送出出場委託。唯讀驗證期間禁止送單與撤單。'],
          ['沒有進場區','兩個讀取真實部位的模式都從券商回報取得部位。要進場請用原交易平台，等待回報並核對。'],
          ['商品與交易別','支援一般盤股票及符合條件、有有效價格範圍的新臺幣 ETF，每張 1,000 股或單位。現股、信用分開核對。資券當沖只配對融資買和融券賣。零股、盤後與例外時段不在範圍內。']
        ],
        example:['同一檔買進 3 張','若券商先回報成交 1 張，監控先以 1,000 股計算。還掛著的 2 張可以在「在途委託」追蹤，成交後才會增加部位。']},
      {id:'orders', title:'掛單與成交紀錄', heading:'為什麼只看到成交單？',
        lead:'先到「帳本與紀錄 → 委託」按「只看掛單」。沒有符合的紀錄時，再看「待確認」和「部位監控」。',
        rows:[
          ['等待觸價','停利、停損和停板保護是監控條件。尚未觸發，或尾盤還在等有效報價時，沒有新委託，也沒有單號。'],
          ['已掛未成交','已取得單號，成交量為 0。部分成交表示仍有餘量在場。全部成交、撤單、拒單和未送出也保留紀錄。'],
          ['待確認','包含等待送出、等單號、撤單待確認、等待成交明細或原單待核對。先核對原單，避免重複下單。'],
          ['來源與訊號','「雷達」代表由日內出場雷達送出的委託。「其他平台」是券商回報的外部原單。只有成交分配時，會標示原單待核對。模擬訊號未送券商，參考價也不代表成交價。'],
          ['勾選篩選','同類可複選。「更多篩選」可依用途、來源和代號或單號縮小範圍。按「重設」恢復全部。篩選只影響畫面，匯出仍是完整帳本。']
        ],
        example:['掛 3 張，成交 1 張','「3,000 / 1,000」表示委託 3,000 股、成交 1,000 股。還有 2,000 股時標「部分成交」。撤單確認後改標「餘單已撤」，原本成交的 1,000 股仍然有效。']},
      {id:'entry', title:'本機進場與撮合', heading:'限價到了，為什麼還沒成交？',
        lead:'本機模擬看對手方願意成交的價格和張數。只看到最新成交價，還不能確定輪到這張單。',
        rows:[
          ['限價與市價','買進看賣一，賣出看買一。限價買進只接受不高於限價的報價，限價賣出只接受不低於限價的報價。市價不指定價格，仍要有可用對手量。'],
          ['委託效期','ROD 當日有效，未成交部分可繼續等。IOC 立刻撮合，剩下的取消。FOK 必須一次全數成交，否則整筆取消。'],
          ['指定價建倉','選「指定價建倉」，輸入價格和張數後，直接按指定價記入模擬成交。無須等報價，也不會改動市場行情。'],
          ['進場限制','09:00 起，到最後進場時間前可建立部位。仍會檢查商品、方向、整張、價格檔位、當日範圍及額度。出場監控仍要有有效行情。'],
          ['模擬範圍','本機依收到的一檔價量簡化撮合，不模擬交易所排隊順序。實際成交以券商回報為準。']
        ],
        example:['限價 100 元買 3 張','賣一 100.50 元時，ROD 會先掛著。若下單時賣一為 100 元、只剩 1 張，ROD 成交 1 張並續等 2 張，IOC 成交 1 張後撤掉 2 張，FOK 則 3 張都不成交。']},
      {id:'trigger', title:'停利、停損與保護', heading:'哪一筆行情會觸發出場？',
        lead:'用有效的整股成交價判斷，依序檢查停板保護、淨停損、淨停利。'+
          (hybrid ? '目前模式只留下模擬訊號。以下掛單方式適用於本機演練和實單出場。' : '符合條件才開始處理，觸發價、委託價和成交價可能不同。'),
        rows:[
          ['淨停利','多單成交價達到或高於目標，空單達到或低於目標，按目標價掛限價 ROD。價格跳過目標時，仍以目標價委託。'],
          ['淨停損','多單跌到停損價或以下，空單漲到停損價或以上。一般盤中多單從買一往下、空單從賣一往上移 '+sweep+' 掛限價 ROD，增加成交機會。缺一檔時先看最新成交價，並受當日價格範圍限制。'],
          ['停板保護','保護距離為'+guard+'。多單接近跌停、空單接近漲停時優先處理。允許市價時優先掛市價 ROD，只收限價時改掛停板價 ROD。交易狀態未確認時先等。'],
          ['已有掛單','需要換單時先撤原單，核對撤單與成交回報後，只處理剩餘股數。遇到賣出價格限制，還要等符合條件的行情或調整最低賣價。']
        ],
        example:['多單停損範例','假設停損價為 98.20 元，最新成交 98.10 元，買一 98.00 元。這個價位每檔 0.10 元，往下 3 檔會掛 97.70 元。這是賣出可接受的最低價，實際可能成交在更高的價格。']},
      {id:'closing', title:'最佳一檔與尾盤', heading:'尾盤什麼時候會掛單？',
        lead:hybrid ? '目前模式到達出場時間時只記錄訊號。以下掛單時序適用於本機演練和實單模式。' :
          '最佳一檔是目前最有利的對手報價。多單要賣，看最高買價「買一」。空單要買回，看最低賣價「賣一」。',
        rows:[
          [cutoff,'停止本機新進場並撤回本機進場餘單。已持有的部位繼續監控。外部進場單另依出場狀態處理。'],
          [force,loaded && (schedule.force || cfg.force) === '13:25:00' ?
            '已設在最後一盤開始時間，直接進入停板限價階段，沒有先掛最佳一檔的時段。' :
            '開始限定時間出場。一般未平部位依最佳一檔掛限價 ROD。報價抵達時已延遲、沒有對手量或交易狀態不符時先等，可能直到最後一盤才有第一張出場單。'],
          ['等待 '+seconds,'限時單若沒有新成交，再看最佳一檔。同價保留原單，價格改變才撤換。沒有有效一檔時，已掛的單保留。'],
          ['13:25 交接','撤回要替換的單，確認餘量後，多單掛跌停價賣出、空單掛漲停價買回，效期 ROD。已有市價或停板價保護單時保留原單，避免重複出場。'],
          ['13:30 收盤','停止新掛單。最後一盤仍可能沒有成交，請核對未平部位和委託回報。']
        ],
        example:['買一 99.90 元，賣一 100.00 元','手上有 3 張多單，就用買一 99.90 元掛賣。若是空單，則用賣一 100.00 元買回。多單先成交 1 張，等候期滿買一改為 99.80 元，撤單核對後若仍剩 2 張，就只重掛 2 張。']},
      {id:'controls', title:'撤單與停止監控', heading:'手動撤單後，程式還會再掛嗎？',
        lead:'撤單只處理這張單的未成交股數。手動介入後預設繼續監控，同一部位可能再次觸發出場。',
        rows:[
          ['逐筆撤單','到「在途委託」看來源、買賣方向、單號及剩餘股數。按撤單，核對明細並確認後才送出。這裡不提供改價。'],
          ['雷達自動出場單','確認手動介入時，可另勾選停止此部位自動出場。等撤單與成交明細核對完成，才停止該部位監控。停止監控不會平倉。'],
          ['同一部位再加碼','撤單確認前有新增進場成交，舊的停止選項失效。已停止監控後才加碼，介面會提示人工處理，合併後的整筆部位都不會自動出場。'],
          ['其他平台','手動撤單要逐筆確認，沒有停止監控選項。真實部位模擬出場與唯讀驗證都不會送券商撤單。'],
          ['外部進場餘單','實單進場只成交一部分時，若該部位停損、進入限時出場或已有外部平倉，程式會先核對原進場單，並嘗試撤掉未成交餘量，避免出場後又加碼。'],
          ['一鍵全撤','只列出可確認由本程式送出的自動出場單。其他平台、手動進場、來源待核對的單都不在範圍內。確認前請逐筆看明細。'],
          ['撤單待確認','撤單途中仍可能有成交。先等回報並核對數量，避免對同一部位重複送單。']
        ],
        example:['剩下幾張由誰監控？','3 張出場單已成交 1 張，送撤單後又成交 1 張。最後只撤掉 1 張。若保留監控，程式只對剩下的 1 張判斷出場。若勾選停止監控，這 1 張需自行處理。']},
      {id:'settings', title:'交易參數與重掛', heading:'改一個參數會影響什麼？',
        lead:bookNote,
        rows:[
          ['淨停利／淨停損', (loaded ? '目前 '+percent(cfg.take_profit)+'／'+percent(cfg.stop_loss)+'。' : '')+
            '以剩餘部位均價和預估成本計算，再對齊商品的價格檔位及當日範圍。比例越大，通常要離均價越遠才觸發。'],
          ['費用與稅率',(loaded ? '每邊手續費 '+percent(cfg.fee)+'、股票賣出稅 '+percent(cfg.tax)+'、借券成本 '+percent(cfg.borrow)+'。' : '')+
            '手續費計入兩邊，借券成本用於空單。ETF 依商品和帳本日期另行試算。輸入費率用小數，例如 0.001 代表 0.1%。'],
          ['停板前保護',guard+'。檔數越多，距離停板越遠就會觸發。多單防跌停、空單防漲停，與一般停損下單時移動的檔數分開。'],
          ['重掛等待',seconds+'。從取得單號或最近一次成交起算。停利逾時先撤餘單，再等新的成交觸價。一般停損重新取價。限時單同價續掛，最後一盤停板單留場等撮合。'],
          ['進出場時間','最後進場不可晚於尾盤出場。若把出場時間提前到進場截止之前，程式會同步提前截止。尾盤出場最晚為 13:25。'],
          ...(paper ? [['進場額度',(loaded ? '每日累計開倉預占上限 '+Number(cfg.daily_limit).toLocaleString('zh-TW')+' 元。' : '')+
            '只限制本機模擬進場。做多依預占價格、做空依漲停價乘股數估算。']] : [])
        ],
        example:example ? ['用目前參數試算股票多單','假設均價 100.00 元，當日價格範圍 90.00 至 110.00 元。程式算出的淨停利目標為 '+money(example.tp)+' 元，淨停損觸發價為 '+money(example.sl)+' 元。'] :
          ['等候時間重算','假設等待 30 秒，10:00:00 取得單號、10:00:20 部分成交，若沒有下一筆成交，最快 10:00:50 再檢查是否要撤換。']},
      {id:'clock', title:'行情、校時與斷線', heading:'有收到行情，為什麼還在等？',
        lead:clockInfo(b.market_clock).detail,
        rows:[
          ['連線與更新','沒有新成交、買賣掛單也沒變時，可能一段時間都沒有新行情。系統訊息會分開顯示連線、訂閱、最後收包和成交時間。單憑多久沒更新，無法判斷是否斷線。'],
          ['停利與停損','有效整股成交才會觸發。五檔變動、試撮和遲到的舊成交不會觸發。一般停損掃價時，若沒有可用的對手價，就從觸發成交價計算。核對期間沒有新行情，原決定仍保留。'],
          ['自動校時','登入後比對多個公開時間源。至少兩個來源一致且通過檢查才採用。三種模式共用程式內的校正時間，不改 Windows，也不會把帳號或行情送給時間源。'],
          ['更新與備援','正常每 30 分鐘更新。電腦喚醒、同一檔連續兩次時間異常時會要求複查，短時間內的重複請求會合併。失敗每 5 分鐘重試，上次成功結果最多沿用 2 小時。'],
          ['時間仍異常','到「帳本與紀錄 → 系統訊息」看行情診斷。先核對時間，再看訂閱、收包、採用成交及一檔狀態。校時不會把真正延遲的行情變成新報價。'],
          ['連線中斷','程式會嘗試恢復連線、訂閱和帳務核對。恢復前看「系統訊息」，實單請另向券商核對原單與庫存，避免重複下單。']
        ],
        example:['電腦慢了 4 秒','電腦顯示 13:19:56，程式校正 +4 秒後為 13:20:00。若尾盤出場設為 13:20，此時就進入限時出場。能否掛出仍取決於有效一檔、部位與原單狀態。']},
      {id:'book', title:'帳務、回看與結束', heading:'加碼、反向成交和重開怎麼記？',
        lead:'同一帳號、同標的、同交易別的當日成交依部位週期核對。既有庫存另外保留，帳務有差異時先查核。',
        rows:[
          ['同向加碼','合併到同一個持倉週期，依剩餘股數和成本重算均價及出場門檻。全部了結後重新進場，會開始新的週期。'],
          ['反向成交','先抵銷原部位，只有超過原持有量的部分才可能建立反向部位。資券、現股各自配對，實際納管仍需券商回報與庫存核對一致。'],
          ['回報不一致','保留原單並補查，不直接當成已成交。到「券商回報」比對原單和成交，再用「核對委託與庫存」確認狀態。跨平台資料依券商實際回傳為準。'],
          ['逐筆確認與略過','實單模式可在警告區按「逐筆處理部位」，或點開部位圖示，選「移交手動並收起圖示」。確認後，該筆停利、停損和尾盤出場都會停止。持股、損益和核對警示會保留，可在「列表」查看。若這一輪再加碼，合併部位仍須手動處理。'],
          ['現股改為續抱','前日現股多單跨日卡住時，核對原單後按「確認續抱」。若逐筆略過，請繼續檢視今日納管範圍。昨天留一張、今天再買一張，保留庫存與今日現股應各為 1,000 股。'],
          ['手動重置帳本','重新核對仍無法恢復時，才使用整個帳號的重置功能。未結委託、撤單或成交明細待確認時，請先查券商回報。重建會保留原帳本，不會送單或撤單。核對股數後另按「檢視並恢復自動出場」，若已到出清時間，恢復後可能立即送單。'],
          ['離線重開','本機演練接續未平倉部位時，會等每檔都有新成交再自動核對。若顯示「本機帳本等待核對」，可按右上角「核對委託與庫存」。核對通過後才能進場，原單不會重送。'],
          ['查過去的紀錄','「帳本與紀錄」看目前帳本。「紀錄回看」可切到已錄製的時間點，看到當時收到的資料。切換篩選與回看都不會送單。'],
          ['結束程式','右上角關閉或「結束程式」會先要求確認，再保存帳本、登出並停止引擎。結束不會代為撤單或平倉。瀏覽器模式只關閉分頁，服務仍在運作。']
        ],
        example:['同一檔先買後賣','買進 2 張、再買進 1 張，合併為 3 張多單。賣出 2 張後剩 1 張。再賣出 1 張才結束該週期。']}
    ];
  }

  function mount(dialog, getState) {
    const search = dialog.querySelector('input'), nav = dialog.querySelector('[role=tablist]');
    const content = dialog.querySelector('[role=tabpanel]'), noResults = dialog.querySelector('.guide-no-results');
    const make = (tag, text) => {
      const node = document.createElement(tag);
      if (text != null) node.textContent = text;
      return node;
    };
    let pages, current, matches;
    function select(item, focus = false) {
      current = item;
      for (const button of nav.children) {
        const selected = button.dataset.topic === item?.id;
        button.setAttribute('aria-selected', String(selected));
        button.tabIndex = selected ? 0 : -1;
        if (focus && selected) button.focus();
      }
      content.hidden = !item;
      noResults.hidden = !!item;
      if (!item) return;
      content.setAttribute('aria-labelledby', 'topic-'+item.id);
      const lead = make('p',item.lead), list = make('dl'), example = make('section');
      lead.className = 'guide-lead';
      example.className = 'guide-example';
      example.append(make('h4','例子 · '+item.example[0]), make('p', item.example[1]));
      for (const [question, answer] of item.rows) list.append(make('dt', question), make('dd', answer));
      content.replaceChildren(make('h3',item.heading), lead, list, example);
      content.scrollTop = 0;
    }
    function update() {
      const normalize = str => str.normalize('NFKC').toLowerCase().replace(/\s/g,'');
      const terms = search.value.trim().split(/\s+/).map(normalize);
      matches = pages.filter(t => {
        const text = normalize([t.title,t.heading,t.lead,...t.rows.flat(),...t.example].join(' '));
        return terms.every(term => text.includes(term));
      });
      nav.replaceChildren(...matches.map(t => {
        const button = make('button', t.title);
        button.type = 'button';
        button.dataset.topic = t.id;
        button.id = 'topic-'+t.id;
        button.setAttribute('role','tab');
        button.setAttribute('aria-controls',content.id);
        button.onclick = () => select(t);
        return button;
      }));
      select(matches.includes(current) ? current : matches[0]);
    }
    search.oninput = update;
    search.onkeydown = e => {
      if (matches.length && ['Enter','ArrowDown'].includes(e.key)) {
        e.preventDefault();
        select(current, true);
      }
    };
    nav.onkeydown = e => {
      if (!matches.length) return;
      const index = matches.indexOf(current);
      const next = {ArrowDown:index+1,ArrowUp:index-1,Home:0,End:matches.length-1}[e.key];
      if (next == null) return;
      e.preventDefault();
      select(matches[(next+matches.length) % matches.length], true);
    };
    noResults.querySelector('button').onclick = () => { search.value='';update();search.focus(); };
    return (topic = 'modes') => {
      const state = getState() || {};
      dialog.querySelector('.guide-mode').textContent = modeLabel(state.broker || {});
      pages = topics(state);
      current = pages.find(t => t.id === topic);
      search.value = '';
      update();
      dialog.showModal();
      search.focus();
    };
  }
  return {topics, clockInfo, mount};
})();
if (typeof module === 'object' && module.exports) module.exports = DeskGuide;
