'use strict';
// A persistent scene: quote polling updates data without restarting its current or residents.
window.Aquarium=(()=>{
  const hash=text=>Array.from(text).reduce((n,c)=>Math.imul(n^c.charCodeAt(0),16777619)>>>0,2166136261);
  const random=seed=>()=>{seed|=0;seed=seed+0x6d2b79f5|0;let n=Math.imul(seed^seed>>>15,1|seed);n^=n+Math.imul(n^n>>>7,61|n);return((n^n>>>14)>>>0)/4294967296};
  const ears={
    cat:'<path d="M45 66 36 17 87 42M153 42 204 17 195 66"/><path class="inner-ear" d="m49 49-3-17 21 12m106 0 21-12-3 17"/>',
    dog:'<path d="M70 40C29 17 10 39 23 95Q33 112 47 92L65 60M170 40c41-23 60-1 47 55q-10 17-24-3l-18-32"/>',
    elephant:'<ellipse cx="28" cy="100" rx="23" ry="37"/><ellipse cx="212" cy="100" rx="23" ry="37"/><path d="M109 218v10q0 13 14 8l9-5" fill="none" stroke-width="9"/>',
    bear:'<circle cx="58" cy="41" r="24"/><circle cx="182" cy="41" r="24"/><circle class="inner-ear" cx="58" cy="41" r="12"/><circle class="inner-ear" cx="182" cy="41" r="12"/>',
    rabbit:'<path d="M67 50C37 8 59-15 77 14l16 24M147 38l16-24c18-29 40-6 10 36"/><path class="inner-ear" d="m72 29-7-15m103 15 7-15"/>',
    panda:'<circle class="dark-ear" cx="58" cy="42" r="24"/><circle class="dark-ear" cx="182" cy="42" r="24"/>',
    fox:'<path d="M47 65 27 15 88 40M152 40l61-25-20 50"/><path class="inner-ear" d="m47 45-7-16 24 14m112 0 24-14-7 16"/>',
    koala:'<circle cx="37" cy="65" r="28"/><circle cx="203" cy="65" r="28"/><circle class="inner-ear" cx="37" cy="65" r="16"/><circle class="inner-ear" cx="203" cy="65" r="16"/>',
    pig:'<path d="M67 42Q16 12 27 52l18 19M173 42q51-30 40 10l-18 19"/>',
    owl:'<path d="M49 60 39 25l40 18M161 43l40-18-10 35"/><path class="inner-ear" d="m45 122-14 8 15 9m149-17 14 8-15 9"/>'
  };
  const details={
    cat:'<g class="animal-tail"><path d="M213 174c33 4 37 35 19 38-16 3-18-14-7-15" fill="none" stroke-width="7"/></g><g class="animal-whiskers"><path d="m23 137-24-6m23 14-26 3m221-11 24-6m-23 14 26 3" fill="none"/></g><path class="animal-tooth" d="m106 216 4 11 6-11m8 0 6 11 4-11"/>',
    dog:'<g class="animal-tail"><path d="M213 175q32-3 28-32-14 7-17 29"/></g><path class="animal-muzzle" d="M103 218q9-11 17-1 9-10 18 1-9 11-18 3-8 8-17-3"/><path class="animal-tongue" d="M115 223v8q5 8 10 0v-8"/>',
    elephant:'<g class="animal-tail"><path d="M215 177q24 9 20 27" fill="none"/><path d="m230 201 8-2 4 13-12-2z"/></g><path class="animal-tooth" d="M89 209q-10 17-22 13 15-7 12-19m72 6q10 17 22 13-15-7-12-19"/>',
    bear:'<g class="animal-tail"><circle cx="223" cy="184" r="13"/></g><g class="animal-paws"><path d="M28 165q-17 2-12 16 4 12 20 1m176-17q17 2 12 16-4 12-20 1"/><path d="m18 171 2 5m5-9 2 5m193-1-2 5m-5-9-2 5" fill="none"/></g>',
    rabbit:'<g class="animal-tail"><circle cx="224" cy="184" r="15"/><circle cx="231" cy="181" r="5" class="animal-muzzle"/></g><g class="animal-whiskers"><path d="m24 140-21-5m22 13-23 4m214-12 21-5m-22 13 23 4" fill="none"/></g><path class="animal-tooth" d="M110 215h10v17h-8zm10 0h10l-2 17h-8z"/>',
    panda:'<g class="animal-tail"><circle class="dark-ear" cx="222" cy="183" r="12"/></g><path class="dark-ear" d="M17 149q-8 14 6 24l12-12m188-12q8 14-6 24l-12-12"/><path class="animal-tooth" d="m111 216 3 9 6-9m3 0 6 9 3-9"/>',
    fox:'<g class="animal-tail"><path d="M209 183q36-31 40 6c3 24-28 37-36 12q19 7 18-6"/><path class="animal-muzzle" d="M239 205q-17 11-24-1l-2-3q13 4 20-2"/></g><g class="animal-whiskers"><path d="m26 142-22-7m23 15-23 4m210-12 22-7m-23 15 23 4" fill="none"/></g><path class="animal-tooth" d="m106 215 5 12 6-11m7 0 6 11 5-12"/>',
    koala:'<g class="animal-tail"><circle cx="223" cy="183" r="10"/></g><ellipse class="dark-ear" cx="120" cy="217" rx="10" ry="7"/><path class="animal-muzzle" d="m22 160-9 13 7 4 10-12m188-5 9 13-7 4-10-12"/>',
    pig:'<g class="animal-tail"><path d="M218 178q28 12 24 28-5 15-16 4-9-12 3-16 12-3 11 10" fill="none" stroke-width="4"/></g><ellipse class="animal-inner-detail" cx="120" cy="217" rx="16" ry="10"/><path d="M114 215v4m12-4v4" stroke-width="3"/>',
    owl:'<g class="animal-tail"><path d="m213 183 19 15-4 9-22-12m11-10 19 11-4 9"/></g><path class="animal-beak" d="m112 215 8 13 8-13z"/><path class="animal-feathers" d="m26 158 7 8-9 3m190-11-7 8 9 3" fill="none"/>'
  };
  const scenes=new Map();
  function install(container,options={}){
    if(scenes.has(container))return scenes.get(container).field;
    const root=container;root.classList.add('aquarium');
    const backdrop=document.createElement('div');backdrop.className='bubble-backdrop';backdrop.setAttribute('aria-hidden','true');
    const rng=random(52026);
    for(let i=0;i<30;i++){
      const particle=document.createElement('i');particle.className='ambient-bubble';
      particle.style.cssText=`--particle-size:${(9+rng()*43).toFixed(1)}px;--lane:${(rng()*100).toFixed(2)}%;--rise-duration:${(21+rng()*30).toFixed(2)}s;--rise-delay:${(-rng()*52).toFixed(2)}s;--sway:${(6+rng()*15).toFixed(1)}px;--particle-opacity:${(.22+rng()*.3).toFixed(2)}`;
      backdrop.append(particle);
    }
    const field=document.createElement('div');field.className='bubble-field';
    field.append(...root.childNodes);root.append(backdrop,field);
    const scene={root,field,signature:'',frame:0,customLayout:options.layout};scenes.set(root,scene);
    new ResizeObserver(()=>schedule(root)).observe(root);
    return field;
  }
  function decorate(node,ticket,preferredAnimal){
    const seed=hash(ticket),animal=Object.hasOwn(ears,preferredAnimal)?preferredAnimal:Object.keys(ears)[seed%Object.keys(ears).length];
    node.dataset.animal=animal;
    const rim=document.createElement('span');rim.className='animal-rim';rim.setAttribute('aria-hidden','true');
    rim.innerHTML='<svg viewBox="0 0 240 240" focusable="false"><g class="animal-ears">'+ears[animal]+'</g><g class="animal-details">'+details[animal]+'</g><circle class="rim-blush" cx="27" cy="138" r="5"/><circle class="rim-blush" cx="213" cy="138" r="5"/></svg>';
    node.prepend(rim);
    node.style.setProperty('--drift-duration',(12+seed%600/100).toFixed(2)+'s');
    node.style.setProperty('--drift-delay',(-((seed>>>4)%1800)/100).toFixed(2)+'s');
    node.style.setProperty('--drift-x',(3+seed%4)+'px');node.style.setProperty('--drift-y',(5+(seed>>>8)%4)+'px');
  }
  function createBubble(ticket,select){
    const node=document.createElement('button');
    node.type='button';node.className='bubble';node.dataset.ticket=ticket;
    node.innerHTML='<strong></strong><span class="bubble-name"></span><span class="bubble-price"><small></small><span></span></span><span class="bubble-quote-note" hidden></span><span class="bubble-pnl"><small>試算</small><span class="bubble-pnl-value"></span></span><span class="bubble-pct"></span><span class="bubble-status"></span>';
    decorate(node,ticket);
    node.addEventListener('click',select);
    return node;
  }
  function updatePrice(node,value,{fresh=true,at='',label:labelText,animate=true}={}){
    const row=node.querySelector('.bubble-price');if(!row)return;
    const price=value==null?NaN:Number(value),valid=Number.isFinite(price)&&price>0;
    const text=valid?price.toLocaleString('zh-TW',{minimumFractionDigits:2,maximumFractionDigits:2}):'—';
    const label=row.querySelector('small'),number=row.querySelector('span');
    label.textContent=valid?(labelText||(fresh?'現價':'最後成交')):'等待行情';
    row.classList.toggle('stale',!fresh||!valid);row.title=at?'成交行情時間：'+at:'尚無有效成交行情';
    if(animate&&valid&&fresh&&node._bubblePrice!=null&&node._bubblePrice!==price&&!matchMedia('(prefers-reduced-motion: reduce)').matches){
      number.getAnimations().forEach(a=>a.cancel());
      number.animate([{backgroundColor:price>node._bubblePrice?'var(--price-up-flash,#f5d3dd)':'var(--price-down-flash,#cceadd)'},{backgroundColor:'transparent'}],{duration:500});
    }
    if(number.textContent!==text)number.textContent=text;
    node._bubblePrice=valid&&fresh?price:null;
  }
  function arrive(node){
    if(!matchMedia('(prefers-reduced-motion: reduce)').matches)node.animate([{opacity:0,filter:'blur(3px)'},{opacity:1,filter:'blur(0)'}],{duration:700,easing:'ease-out'});
  }
  function depart(node,done){
    node.dataset.departing='true';node.classList.add('departing');node.setAttribute('aria-hidden','true');node.tabIndex=-1;
    if(matchMedia('(prefers-reduced-motion: reduce)').matches){done();return}
    const animation=node.animate([{opacity:1,translate:'-50% -50%',scale:'1'},{opacity:0,translate:'-50% calc(-50% - 48px)',scale:'1.12'}],{duration:1100,easing:'ease-out',fill:'forwards'});
    animation.finished.then(done,done);
  }
  function schedule(container){
    const selected=container?[scenes.get(container)]:scenes.values();
    for(const scene of selected)if(scene&&!scene.frame)scene.frame=requestAnimationFrame(()=>{scene.frame=0;layout(scene)});
  }
  function layout(scene){
    const{root,field,customLayout}=scene;
    if(!root||!root.clientWidth||!root.clientHeight)return;
    const nodes=Array.from(field.querySelectorAll('.bubble')),w=root.clientWidth,h=root.clientHeight;
    const key=[w,h,...nodes.map(n=>n.dataset.ticket)].join(':');if(key===scene.signature)return;scene.signature=key;
    root.style.setProperty('--aquarium-height',h+'px');
    if(customLayout){customLayout({root,field,nodes,w,h});return}
    const pad=128,gap=252,columns=Math.max(1,Math.floor((w-12)/gap));
    let extent=Math.max(h,Math.ceil(nodes.length/columns)*gap+12);
    const centers=nodes.map(node=>{const rng=random(hash(node.dataset.ticket));return{x:pad+rng()*Math.max(0,w-2*pad),y:pad+rng()*Math.max(0,extent-2*pad)}});
    // A bounded relaxation preserves random seeds while distributing residents through the water.
    for(let pass=0;pass<220;pass++){
      for(let i=0;i<centers.length;i++)for(let j=i+1;j<centers.length;j++){
        const a=centers[i],b=centers[j],dx=b.x-a.x,dy=b.y-a.y,d=Math.hypot(dx,dy)||.01;
        if(d<gap){const force=(gap-d)/2+.05,x=dx/d*force,y=dy/d*force;a.x-=x;a.y-=y;b.x+=x;b.y+=y}
      }
      centers.forEach(p=>{p.x=Math.max(pad,Math.min(w-pad,p.x));p.y=Math.max(pad,Math.min(extent-pad,p.y))});
    }
    for(let i=0;i<nodes.length;i++){
      const p=centers[i];
      // Crowded scenes retain guaranteed scroll access rather than overlap monitoring labels.
      if(centers.slice(0,i).some(c=>Math.hypot(c.x-p.x,c.y-p.y)<gap-2)){p.y=Math.max(...centers.slice(0,i).map(c=>c.y+gap));extent=Math.max(extent,p.y+pad)}
      nodes[i].style.left=p.x.toFixed(1)+'px';nodes[i].style.top=p.y.toFixed(1)+'px';
    }
    field.style.height=Math.max(h,extent)+'px';
    root.classList.toggle('aquarium-crowded',extent>h+1);
  }
  return {install,decorate,createBubble,updatePrice,arrive,depart,schedule};
})();
