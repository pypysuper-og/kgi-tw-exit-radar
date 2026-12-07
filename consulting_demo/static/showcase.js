/* A deterministic, display-only story. No broker, account, ledger or network API. */
(function(host,factory){
  const showcase=factory();
  if(typeof module==='object'&&module.exports)module.exports=showcase;
  else host.Showcase=showcase;
})(typeof window==='undefined'?globalThis:window,()=>{
  'use strict';
  const duration=90,departureDuration=1.8;
  const priceReference=Object.freeze({date:'2026-11-06',source:'精誠資訊盤後值大排行',url:'https://fdc.syspower.com.tw/rankservlet?QDataItem=&kind=G7'});
  const positions=Object.freeze([
    {id:'showcase-2330',symbol:'2330',name:'台積電',side:'LONG',lots:2,cost:2135,tick:5,enter:3,exit:18,target:2.4,animal:'cat'},
    {id:'showcase-2317',symbol:'2317',name:'鴻海',side:'LONG',lots:3,cost:224.5,tick:.5,enter:8,exit:32,target:-1.5,animal:'rabbit'},
    {id:'showcase-2454',symbol:'2454',name:'聯發科',side:'SHORT',lots:1,cost:3390,tick:5,enter:13,exit:42,target:2.1,animal:'fox'},
    {id:'showcase-2308',symbol:'2308',name:'台達電',side:'LONG',lots:2,cost:1055,tick:5,enter:23,exit:56,target:1.7,animal:'dog'},
    {id:'showcase-2330-2',symbol:'2330',name:'台積電',side:'LONG',lots:1,cost:2180,tick:5,enter:27,exit:66,target:-1.3,animal:'cat'},
    {id:'showcase-2881',symbol:'2881',name:'富邦金',side:'SHORT',lots:4,cost:148,tick:.5,enter:37,exit:75,target:-1.2,animal:'elephant'},
    {id:'showcase-2382',symbol:'2382',name:'廣達',side:'LONG',lots:2,cost:290.5,tick:.5,enter:47,exit:81,target:2.6,animal:'pig'},
    {id:'showcase-2317-2',symbol:'2317',name:'鴻海',side:'LONG',lots:2,cost:222,tick:.5,enter:52,exit:71,target:1.8,animal:'rabbit'},
    {id:'showcase-2454-2',symbol:'2454',name:'聯發科',side:'SHORT',lots:1,cost:3330,tick:5,enter:61,exit:86,target:1.2,animal:'fox'}
  ].map(Object.freeze));
  const narration=[
    [0,'01 / 成交回報','先有成交，才有部位。','第一筆示意成交即將進來。收到成交回報後，股票、方向與股數才會出現在泡泡裡。'],
    [3,'01 / 成交回報','第一筆成交，長出第一顆泡泡。','台積電的示意買進成交已確認，兩張部位進入監控。接下來，其他股票也會陸續加入。'],
    [8,'01 / 成交回報','鴻海也進場了。','兩顆泡泡各自顯示股票、張數、現價與損益試算。'],
    [13,'01 / 成交回報','多單、空單同時監控。','聯發科示意空單加入。空單在價格低於進場價時出現正的價差損益。'],
    [18,'02 / 出入場交錯','台積電停利，第一顆泡泡離場。','出場回報確認後，泡泡淡出，損益從未實現轉入已實現。'],
    [23,'02 / 出入場交錯','台達電接著進場。','新泡泡加入監控，其餘持有部位繼續跟著行情變動。'],
    [27,'02 / 出入場交錯','台積電開始新一輪。','這次買進一張，損益從新的成交價開始計算。上一輪停利仍留在出場摘要。'],
    [32,'02 / 出入場交錯','鴻海停損出場。','泡泡淡出，下方出場摘要保留這筆虧損試算。'],
    [37,'02 / 出入場交錯','富邦金空單加入。','各部位隨自己的行情更新。獲利時泡泡放大，虧損時泡泡縮小。'],
    [42,'02 / 出入場交錯','聯發科買回停利。','空單以買回成交出場，這筆試算損益轉入已實現。'],
    [47,'02 / 出入場交錯','廣達成交進場。','新進場和已出場的試算紀錄可以同時看到。'],
    [52,'02 / 出入場交錯','鴻海再次進場。','這一輪買進兩張，泡泡顯示新部位的現價與損益。'],
    [56,'02 / 出入場交錯','台達電停利出場。','下方顯示最近三筆出場，上方持續累計整段展示的已實現損益。'],
    [61,'02 / 出入場交錯','聯發科再開一筆空單。','最後一筆示意進場成交，場上部位接著陸續收尾。'],
    [66,'03 / 完成出場','台積電第二輪停損。','同一檔股票的兩輪部位各自結算，這次虧損也會反映在已實現損益。'],
    [71,'03 / 完成出場','鴻海第二輪停利。','新的出場成交更新筆數與損益，其他泡泡仍持續監控。'],
    [75,'03 / 完成出場','富邦金買回停損。','示意出場回報確認後，廣達與聯發科仍在場上。'],
    [81,'03 / 完成出場','廣達停利，剩下最後一筆。','聯發科空單仍在監控，等待買回成交回報。'],
    [86,'03 / 完成出場','聯發科買回，所有部位完成出場。','最後一顆泡泡淡出，成交筆數與累計損益留在畫面上。'],
    [90,'放映完成','從進場、行情變化到出場，完整走完一輪。','這段放映全部使用合成資料。你可以重新播放，或返回原本的工作台。']
  ];
  const events=positions.flatMap(p=>[
    {at:p.enter,kind:'進場成交',text:p.name+' · '+p.lots+' 張'+(p.side==='LONG'?'買進':'賣出')+'成交'},
    {at:p.exit,kind:p.target>0?'停利出場':'停損出場',text:p.name+' · '+p.lots+' 張出場成交'}
  ]).sort((a,b)=>a.at-b.at);
  function quote(position,time){
    const age=Math.min(position.exit-position.enter,Math.max(0,time-position.enter));
    const sampled=time>=position.exit?age:Math.floor(age/.65)*.65;
    const progress=sampled/(position.exit-position.enter),direction=position.side==='LONG'?1:-1;
    const wave=(Math.sin(sampled*.63+position.enter)-Math.sin(position.enter))*.65*Math.sin(progress*Math.PI);
    const percent=position.target*progress+wave;
    return Number((Math.round(position.cost*(1+percent/100*direction)/position.tick)*position.tick).toFixed(2));
  }
  function snapshot(seconds){
    const time=Math.max(0,Math.min(duration,Number(seconds)||0));
    const filled=positions.filter(p=>time>=p.enter),closed=positions.filter(p=>time>=p.exit);
    const project=p=>{
      const price=quote(p,time),direction=p.side==='LONG'?1:-1;
      const pnl=Math.round((price-p.cost)*p.lots*1000*direction);
      return {...p,price,pnl,pct:(price-p.cost)/p.cost*100*direction,
        phase:time>=p.exit?'exiting':'active',departure:Math.max(0,Math.min(1,(time-p.exit)/departureDuration))};
    };
    const residents=filled.filter(p=>time<p.exit+departureDuration).map(project);
    const active=residents.filter(p=>p.phase==='active');
    const history=closed.map(project).reverse();
    const caption=narration.filter(n=>n[0]<=time).at(-1);
    return {time,residents,active:active.length,filled:filled.length,closed:closed.length,
      unrealized:active.reduce((n,p)=>n+p.pnl,0),realized:history.reduce((n,p)=>n+p.pnl,0),history,
      caption:{at:caption[0],step:caption[1],title:caption[2],copy:caption[3]},
      event:events.filter(e=>e.at<=time).at(-1)||null,complete:time===duration};
  }
  function mount(root,{onReturn}={}){
    const doc=root.ownerDocument,win=doc.defaultView,$=id=>root.querySelector('#'+id);
    const money=n=>(n>0?'+':n<0?'−':'')+'$'+Math.abs(n).toLocaleString('zh-TW');
    const number=(n,d=2)=>n.toLocaleString('zh-TW',{minimumFractionDigits:d,maximumFractionDigits:d});
    const clock=t=>Math.floor(t/60).toString().padStart(2,'0')+':'+Math.floor(t%60).toString().padStart(2,'0');
    const write=(node,text)=>{if(node.textContent!==text)node.textContent=text};
    const residents=new Map();
    const speed=$('showcase-speed');
    let rate=Number(speed.value),phase='idle',elapsed=0,origin=0,frame=0,lastTick=-1,lastCaption=-1,lastHistory='';
    const elapsedAt=now=>Math.min(duration,Math.max(0,(now-origin)*rate/1000));
    const field=win.Aquarium.install($('showcase-aquarium'),{layout:({field,nodes,w,h})=>{
      const height=Math.max(1,h-62),width=Math.max(1,w-28),count=nodes.length;
      let best={scale:0,columns:1,rows:1};
      for(let columns=1;columns<=Math.max(1,count);columns++){
        const rows=Math.ceil(count/columns)||1;
        const scale=Math.min(1.08,(width/columns-26)/262,(height/rows-8)/252);
        if(scale>best.scale)best={scale,columns,rows};
      }
      field.style.height=h+'px';field.style.setProperty('--scene-scale',Math.max(.25,best.scale).toFixed(3));
      nodes.forEach((node,index)=>{
        const column=index%best.columns,row=Math.floor(index/best.columns);
        const rowCount=Math.min(best.columns,count-row*best.columns);
        const cellWidth=width/best.columns,cellHeight=height/best.rows;
        const jitter=(index%2?1:-1)*Math.min(10,cellHeight*.035);
        node.style.left=(14+(best.columns-rowCount)*cellWidth/2+(column+.5)*cellWidth).toFixed(1)+'px';
        node.style.top=(35+(row+.5)*cellHeight+jitter).toFixed(1)+'px';
      });
    }});
    function render(force=false){
      const tick=Math.floor(elapsed*5);if(!force&&tick===lastTick)return;lastTick=tick;
      const view=snapshot(elapsed),ids=new Set(view.residents.map(p=>p.id));
      for(const[id,node]of residents)if(!ids.has(id)){node.remove();residents.delete(id)}
      for(const p of view.residents){
        let node=residents.get(p.id);
        if(!node){
          node=doc.createElement('div');node.dataset.ticket=p.id;node.setAttribute('role','img');
          node.innerHTML='<strong></strong><span class="bubble-name"></span><span class="bubble-price"><small>現價</small><span></span></span><span class="bubble-pnl"><small>試算</small><span class="bubble-pnl-value"></span></span><span class="bubble-pct"></span><span class="bubble-status"></span>';
          win.Aquarium.decorate(node,p.id,p.animal);field.append(node);win.Aquarium.arrive(node);residents.set(p.id,node);
        }
        node.className='bubble showcase-bubble '+(p.pnl>0?'gain':p.pnl<0?'loss':'')+(p.phase==='exiting'?' leaving':'');
        node.dataset.phase=p.phase;
        node.style.setProperty('--diameter',Math.round(Math.max(164,Math.min(218,184+p.pct*13)))+'px');
        node.style.setProperty('--drift-y',(6+Math.min(5,Math.abs(p.pct)))+'px');
        node.style.setProperty('--depart-opacity',String(1-p.departure));
        node.style.setProperty('--depart-y',(p.departure*58)+'px');
        node.style.setProperty('--depart-scale',String(1+p.departure*.16));
        node.style.setProperty('--depart-ring',String(1+p.departure*.45));
        write(node.querySelector('strong'),p.symbol+' '+(p.side==='LONG'?'多':'空'));
        write(node.querySelector('.bubble-name'),p.name+' · '+p.lots+' 張');
        win.Aquarium.updatePrice(node,p.price,{at:'展示時間 09:'+clock(elapsed)});
        write(node.querySelector('.bubble-pnl-value'),money(p.pnl));
        write(node.querySelector('.bubble-pct'),(p.pct>0?'+':'')+number(p.pct)+'% 報酬率試算');
        write(node.querySelector('.bubble-status'),p.phase==='exiting'?(p.pnl>0?'停利成交 · 已出場':'停損成交 · 已出場'):'部位監控中');
        node.setAttribute('aria-label',p.name+' '+p.lots+' 張，示意現價 '+number(p.price)+'，'+(p.phase==='exiting'?'出場成交':'持有部位'));
      }
      win.Aquarium.schedule();
      write($('showcase-active'),String(view.active));write($('showcase-filled'),view.filled+' 筆');write($('showcase-closed'),view.closed+' 筆');
      for(const[key,value]of [['unrealized',view.unrealized],['realized',view.realized]]){
        write($('showcase-'+key),money(value));$('showcase-'+key).className=value>0?'showcase-positive':value<0?'showcase-negative':'';
      }
      write($('showcase-clock'),'09:'+clock(elapsed));write($('showcase-elapsed'),clock(elapsed));$('showcase-progress').value=elapsed;
      if(view.caption.at!==lastCaption){
        lastCaption=view.caption.at;write($('showcase-step'),view.caption.step);write($('showcase-caption-title'),view.caption.title);write($('showcase-caption'),view.caption.copy);
      }
      const event=view.event;$('showcase-receipt').hidden=!event||elapsed-event.at>4.5;
      if(event){write($('showcase-receipt-kind'),event.kind);write($('showcase-receipt-copy'),event.text)}
      const history=view.history.slice(0,3),historyKey=history.map(p=>p.id).join(':');
      if(historyKey!==lastHistory){
        lastHistory=historyKey;$('showcase-exits').replaceChildren(...history.map(p=>{
          const item=doc.createElement('div');item.className='showcase-exit-card';
          const name=doc.createElement('span');name.textContent=p.name+' · '+(p.pnl>0?'停利':'停損')+'試算';
          const pnl=doc.createElement('strong');pnl.textContent=money(p.pnl);pnl.className=p.pnl>0?'showcase-positive':'showcase-negative';
          item.append(name,pnl);return item;
        }));
      }
      const cover=phase==='idle'||phase==='complete';$('showcase-cover').hidden=!cover;
      if(phase==='complete'){
        write($('showcase-cover-title'),view.closed+' 筆部位，全部完成出場。');write($('showcase-cover-copy'),'已實現損益試算 '+money(view.realized)+'。');write($('showcase-start'),'↻ 再看一次');
      }
      root.classList.toggle('showcase-paused',phase!=='playing');
      root.dataset.playback=phase;
      write($('showcase-play'),phase==='playing'?'Ⅱ 暫停放映':phase==='paused'?'▶ 繼續放映':phase==='complete'?'↻ 再看一次':'▶ 開始放映');
      write($('showcase-playback-state'),phase==='playing'?'放映中 · 合成資料':phase==='paused'?'放映已暫停':phase==='complete'?'放映完成':'準備放映');
    }
    function advance(now){
      if(phase!=='playing')return;
      elapsed=elapsedAt(now);
      if(elapsed>=duration)phase='complete';render();
      if(phase==='playing')frame=win.requestAnimationFrame(advance);
    }
    function play(){
      if(phase==='playing')return;
      if(phase==='complete')elapsed=0;
      phase='playing';origin=win.performance.now()-elapsed*1000/rate;render(true);frame=win.requestAnimationFrame(advance);
    }
    function pause(){
      if(phase!=='playing')return;
      elapsed=elapsedAt(win.performance.now());
      phase=elapsed>=duration?'complete':'paused';win.cancelAnimationFrame(frame);render(true);
    }
    function restart(){win.cancelAnimationFrame(frame);phase='idle';elapsed=0;lastTick=-1;play()}
    speed.addEventListener('change',()=>{
      const nextRate=Number(speed.value);
      if(phase==='playing'){
        const now=win.performance.now();
        elapsed=elapsedAt(now);
        origin=now-elapsed*1000/nextRate;
      }
      rate=nextRate;
    });
    $('showcase-play').addEventListener('click',()=>phase==='playing'?pause():play());
    $('showcase-start').addEventListener('click',play);$('showcase-restart').addEventListener('click',restart);
    $('showcase-fullscreen').addEventListener('click',async()=>{
      try{if(doc.fullscreenElement===root)await doc.exitFullscreen();else await root.requestFullscreen();write($('showcase-control-note'),'')}
      catch{write($('showcase-control-note'),'目前視窗不支援全螢幕，可放大視窗觀看。')}
    });
    doc.addEventListener('fullscreenchange',()=>{
      const full=doc.fullscreenElement===root;$('showcase-fullscreen').setAttribute('aria-pressed',String(full));write($('showcase-fullscreen'),full?'⛶ 離開全螢幕':'⛶ 全螢幕');
    });
    $('showcase-return').addEventListener('click',async()=>{
      pause();if(doc.fullscreenElement===root)await doc.exitFullscreen().catch(()=>{});
      onReturn?.();
    });
    doc.addEventListener('visibilitychange',()=>{if(doc.hidden)pause()});
    win.addEventListener('pagehide',()=>{pause();win.cancelAnimationFrame(frame)});
    write($('showcase-price-reference'),'起始價參考 '+priceReference.date.replaceAll('-','/')+' 收盤；後續為合成行情');
    $('showcase-price-reference').title=priceReference.source;
    render(true);
    return Object.freeze({setActive(active){if(!active)pause();else win.Aquarium.schedule($('showcase-aquarium'))}});
  }
  return Object.freeze({duration,priceReference,snapshot,mount});
});
