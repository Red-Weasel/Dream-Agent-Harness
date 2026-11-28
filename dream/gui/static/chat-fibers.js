/* DREAM-394. Deterministic, local artwork animation. No conversation data is read. */
(() => {
  'use strict';
  if(window.DreamFibers) return;
  const root=document.documentElement, split=document.querySelector('.split');
  if(!split||!root.classList.contains('companion')) return;
  const source=new URL('dream-fibers.png',document.currentScript.src).href;
  const host=document.createElement('div'), plane=document.createElement('div');
  const artwork=new Image(), canvas=document.createElement('canvas');
  host.className='dream-fibers';host.hidden=true;host.inert=true;
  host.setAttribute('aria-hidden','true');host.dataset.running='false';
  plane.className='dream-fibers-plane';artwork.alt='';artwork.draggable=false;
  // Screen combines emitted light with the underlying art; normal compositing
  // an identical translucent image would leave its brightness unchanged.
  canvas.style.mixBlendMode='screen';
  plane.append(artwork,canvas);host.append(plane);split.prepend(host);
  const ctx=canvas.getContext('2d',{alpha:true});
  const energy=document.createElement('canvas'),energyCtx=energy.getContext('2d',{alpha:true});
  const bloomSource=document.createElement('canvas'),bloomSourceCtx=bloomSource.getContext('2d',{alpha:true});
  const bloomMask=document.createElement('canvas'),bloomMaskCtx=bloomMask.getContext('2d',{alpha:true});
  let bloomReady=false;
  const light=document.createElement('canvas');light.width=128;light.height=128;
  const lightCtx=light.getContext('2d',{alpha:true});
  if(lightCtx){
    const glow=lightCtx.createRadialGradient(64,64,0,64,64,64);
    glow.addColorStop(0,'rgba(255,255,255,.95)');
    glow.addColorStop(.3,'rgba(255,255,255,.55)');
    glow.addColorStop(1,'rgba(255,255,255,0)');
    lightCtx.fillStyle=glow;lightCtx.fillRect(0,0,128,128);
  }
  if(!ctx){host.remove();return;}
  const reducedQuery=matchMedia('(prefers-reduced-motion: reduce)');
  let reducedMotion=reducedQuery.matches;
  const beadCapacity=210,beadTravelMultiplier=3;
  const clamp=(n,min,max)=>Math.min(max,Math.max(min,n));
  const smooth=n=>n*n*(3-2*n);
  // All geometry is traced offline from this exact artwork. No nearest-bright
  // search at runtime: it can jump to a different fiber at crossings.
  let guides=null,beadAssignments=[],sourcePixels=null,pathGroups=[];
  let sourceWidth=0,sourceHeight=0;
  let rejectedPaths=0;
  function prepareGuides(){
    const data=window.DreamFiberPaths;
    if(!data||data.version!==1||!Number.isInteger(data.width)||!Number.isInteger(data.height)||
      data.width<2||data.height<2||data.width>8192||data.height>8192||
      artwork.naturalWidth!==data.width||artwork.naturalHeight!==data.height||
      !Array.isArray(data.paths)||!data.paths.length||data.paths.length>512)return;
    const sourceCanvas=document.createElement('canvas');
    sourceWidth=data.width;sourceHeight=data.height;
    sourceCanvas.width=sourceWidth;sourceCanvas.height=sourceHeight;
    const sourceCtx=sourceCanvas.getContext('2d',{willReadFrequently:true});
    if(!sourceCtx)return;
    try{
      sourceCtx.drawImage(artwork,0,0,sourceWidth,sourceHeight);
      sourcePixels=sourceCtx.getImageData(0,0,sourceWidth,sourceHeight).data;
      const valid=[];
      for(const path of data.paths){
        if(!path||!(typeof path.id==='string'||Number.isInteger(path.id))||typeof path.group!=='string'||
          !Array.isArray(path.points)||path.points.length<2||path.points.length>8192||
          !path.points.every(p=>Array.isArray(p)&&p.length===3&&p.every(Number.isFinite)&&
            p[0]>=0&&p[0]<sourceWidth&&p[1]>=0&&p[1]<sourceHeight&&p[2]>=0&&p[2]<=1)){
          rejectedPaths++;continue;
        }
        const points=path.points.map(p=>({x:p[0]/sourceWidth,y:p[1]/sourceHeight,strength:p[2]}));
        // Orient inward without extending a photographed strand into darkness.
        if(Math.abs(points[0].x-.5)<Math.abs(points[points.length-1].x-.5))points.reverse();
        const lengths=[0];let length=0,continuous=true;
        for(let i=1;i<points.length;i++){
          const d=Math.hypot((points[i].x-points[i-1].x)*2048,(points[i].y-points[i-1].y)*1158);
          if(!d||d>12){continuous=false;break;}
          length+=d;lengths.push(length);
        }
        if(!continuous||length<64){rejectedPaths++;continue;}
        valid.push({id:path.id,group:path.group,points,lengths,length,
          centerY:points.reduce((sum,p)=>sum+p.y,0)/points.length});
      }
      if(!valid.length){sourcePixels=null;return;}
      guides=valid;
      // Round-robin regions first, then fibers within each region. Both the
      // first105 narrow-screen beads and the full210 cover every region evenly.
      const groups=new Map();
      guides.forEach((path,index)=>{
        if(!groups.has(path.group))groups.set(path.group,[]);
        groups.get(path.group).push(index);
      });
      pathGroups=Array.from(groups.keys());
      const buckets=Array.from(groups.values(),indices=>{
        // An evenly dispersed permutation avoids selecting only the topmost
        // fibers when a narrow viewport draws fewer beads than there are paths.
        const sorted=indices.slice().sort((a,b)=>guides[a].centerY-guides[b].centerY);
        const bits=Math.ceil(Math.log2(sorted.length));
        return sorted.map((pathIndex,index)=>{
          let n=index,rank=0;
          for(let bit=0;bit<bits;bit++){rank=rank*2+n%2;n=Math.floor(n/2);}
          return {pathIndex,rank};
        }).sort((a,b)=>a.rank-b.rank).map(entry=>entry.pathIndex);
      }),occurrences=new Map();
      beadAssignments=Array.from({length:beadCapacity},(_,i)=>{
        const bucket=buckets[i%buckets.length];
        const pathIndex=bucket[Math.floor(i/buckets.length)%bucket.length];
        const occurrence=(occurrences.get(pathIndex)||0)+1;
        occurrences.set(pathIndex,occurrence);
        // A van der Corput sequence keeps every prefix spread along a strand.
        let n=occurrence,fraction=0,place=.5;
        while(n){fraction+=(n%2)*place;n=Math.floor(n/2);place*=.5;}
        return {pathIndex,phase:(fraction+(pathIndex*.61803398875)%1)%1};
      });
      if(bloomSourceCtx){
        // Cache only the photographed fibers' blurred violet emission. Sharp
        // dots are separate and retain the original artwork's tiny size caps.
        const pixels=new Uint8ClampedArray(sourcePixels);
        for(let i=0;i<pixels.length;i+=4){
          const violet=Math.max(0,pixels[i+2]-Math.max(pixels[i],pixels[i+1])*.65-10);
          pixels[i+3]=Math.round(clamp(violet/110,0,1)*255);
        }
        sourceCtx.putImageData(new ImageData(pixels,sourceWidth,sourceHeight),0,0);
        bloomSource.width=1024;bloomSource.height=579;
        bloomSourceCtx.shadowColor='#8246e8';bloomSourceCtx.shadowBlur=6;
        bloomSourceCtx.shadowOffsetX=1024;
        bloomSourceCtx.drawImage(sourceCanvas,-1024,0,1024,579);
        bloomReady=true;
      }
    }catch(_){guides=null;beadAssignments=[];sourcePixels=null;bloomReady=false;}
  }
  function pixelSupport(x,y){
    // Bilinear source-pixel support also suppresses a core in a dark gap between
    // baked samples. This reads cached pixels, never the live canvas or layout.
    const px=clamp(x*sourceWidth,0,sourceWidth-1),py=clamp(y*sourceHeight,0,sourceHeight-1);
    const ix=Math.floor(px),iy=Math.floor(py),fx=px-ix,fy=py-iy;
    const violet=(xx,yy)=>{
      const i=(Math.min(sourceHeight-1,yy)*sourceWidth+Math.min(sourceWidth-1,xx))*4;
      return Math.max(0,sourcePixels[i+2]-Math.max(sourcePixels[i],sourcePixels[i+1])*.65-10);
    };
    return smooth(clamp(((violet(ix,iy)*(1-fx)+violet(ix+1,iy)*fx)*(1-fy)+
      (violet(ix,iy+1)*(1-fx)+violet(ix+1,iy+1)*fx)*fy)/55,0,1));
  }
  function fiberPoint(pathIndex,progress){
    const path=guides[pathIndex],distance=clamp(progress,0,1)*path.length;
    let low=0,high=path.lengths.length-1;
    while(low+1<high){const mid=(low+high)>>1;if(path.lengths[mid]<=distance)low=mid;else high=mid;}
    const a=path.points[low],b=path.points[high];
    const fraction=(distance-path.lengths[low])/(path.lengths[high]-path.lengths[low]);
    const x=a.x+(b.x-a.x)*fraction,y=a.y+(b.y-a.y)*fraction;
    return {x,y,strength:Math.min(a.strength+(b.strength-a.strength)*fraction,pixelSupport(x,y)),
      angle:Math.atan2((b.y-a.y)*1158,(b.x-a.x)*2048)};
  }
  let width=0,height=0,pixelRatio=1,ready=false,active=false,running=false;
  let manual=false,destroyed=false,raf=0,lastStamp=null,lastPaint=null,elapsedMs=0;
  let aiWorking=root.dataset.dreamWorking==='true',activity=aiWorking?1:0;
  let frames=0,burstCount=0,beadCount=beadCapacity,beadScale=0,needsPaint=true;
  // Each filament cycle chooses repeatable variations, so review seeks and
  // live motion agree. Adjacent cycles change paths only at zero opacity.
  const seeded=seed=>{
    let x=seed>>>0;x^=x>>>16;x=Math.imul(x,0x7feb352d);x^=x>>>15;
    x=Math.imul(x,0x846ca68b);return ((x^(x>>>16))>>>0)/4294967296;
  };
  function filamentSample(time,workActivity){
    if(!workActivity||!guides)return [];
    // Many dim excitation regions reveal the source's existing fine strands.
    // None of these paths is rendered as a visible line.
    return Array.from({length:56},(_,slot)=>{
      const cycleTime=56000+(slot%8)*7000,position=time/cycleTime+slot*.271;
      const cycle=Math.floor(position),phase=position-cycle;
      const seed=(Math.imul(cycle+1,2654435761)+Math.imul(slot+1,1597334677))>>>0;
      const length=.15+seeded(seed+1)*.16;
      const start=phase*(1-length);
      const fade=smooth(Math.min(1,phase/.24))*smooth(Math.min(1,(1-phase)/.28));
      return {seed,pathIndex:beadAssignments[slot].pathIndex,phase,start,end:start+length,
        spread:20+seeded(seed+3)*16,opacity:workActivity*fade*(.18+seeded(seed+5)*.12)};
    });
  }
  // The sampler uses only its arguments and cached source-image paths. Runtime time advances
  // from rAF timestamps; visibility suspension never catches up missed motion.
  function sample(timeMs,workActivity=0){
    const time=Math.max(0,Number(timeMs)||0),activity=clamp(Number(workActivity)||0,0,1);
    const beads=[];
    for(let i=0;i<beadAssignments.length;i++){
      const assignment=beadAssignments[i],pathIndex=assignment.pathIndex,path=guides[pathIndex];
      // Arc length gives uniform motion on a curved fiber. Short photographed
      // fragments keep the old minimum loop duration instead of flashing past.
      const period=Math.max(9250,path.length/.085);
      const progress=(assignment.phase+time*beadTravelMultiplier/period)%1;
      const p=fiberPoint(pathIndex,progress);
      const fade=smooth(Math.min(1,progress/.08))*smooth(Math.min(1,(1-progress)/.22));
      const size=((i*17)%29)/28,brightness=((i*11)%31)/30;
      // Radii use the established 2048x1158 design scale. Activity changes light,
      // never size; a bead cannot outgrow the photographed dots on resize.
      beads.push({...p,startX:path.points[0].x,endX:path.points[path.points.length-1].x,progress,pathIndex,
        pathId:path.id,group:path.group,distance:progress*path.length,pathLength:path.length,period,
        fiberStrength:p.strength,coreRadius:Math.min(1.4,.45+size*.95),haloRadius:Math.min(2.4,1.1+size*1.3),
        opacity:fade*(.28+brightness*.43)*(1+activity*.23)*p.strength});
    }
    return {timeMs:time,activity,speed:activity*8,beadSpeed:activity*16*beadTravelMultiplier,illumination:guides?activity:0,
      offsetX:0,offsetY:0,beads,
      filaments:filamentSample(time,activity)};
  }
  function paintFiberWakes(scene){
    // A short taper follows each light along its actual curved guide. This is
    // only an alpha mask; source-in below reveals original fiber pixels.
    for(let i=0;i<Math.min(beadCount,scene.beads.length);i++){
      const b=scene.beads[i];
      for(let step=1;step<=3;step++){
        const progress=b.progress-step*18/guides[b.pathIndex].length;
        if(progress<=0)continue;
        const p=fiberPoint(b.pathIndex,progress);
        const angle=p.angle;
        energyCtx.setTransform(energy.width/2048,0,0,energy.height/1158,0,0);
        energyCtx.translate(p.x*2048,p.y*1158);energyCtx.rotate(angle);
        energyCtx.globalAlpha=b.opacity*p.strength*.65/step;
        energyCtx.drawImage(light,-30,-6,60,12);
      }
    }
  }
  function illuminate(scene){
    if(!energyCtx||!lightCtx||!scene.illumination)return;
    const ew=energy.width,eh=energy.height;
    energyCtx.setTransform(1,0,0,1,0,0);
    energyCtx.globalCompositeOperation='source-over';energyCtx.globalAlpha=1;
    energyCtx.clearRect(0,0,ew,eh);
    // These soft energy envelopes are invisible on their own. Source-in keeps
    // only photographed fiber pixels, then additive blending excites those pixels.
    for(let i=0;i<Math.min(beadCount,scene.beads.length);i++){
      const b=scene.beads[i],angle=b.angle;
      energyCtx.setTransform(ew/2048,0,0,eh/1158,0,0);
      energyCtx.translate(b.x*2048,b.y*1158);energyCtx.rotate(angle);
      energyCtx.globalAlpha=b.opacity*(.7+.18*Math.sin(scene.timeMs/2100+i));
      energyCtx.drawImage(light,-70,-16,140,32);
    }
    paintFiberWakes(scene);
    energyCtx.setTransform(1,0,0,1,0,0);energyCtx.globalAlpha=1;
    energyCtx.globalCompositeOperation='source-in';
    energyCtx.drawImage(artwork,0,0,ew,eh);
    ctx.globalCompositeOperation='lighter';
    ctx.globalAlpha=scene.illumination*.16;
    ctx.drawImage(artwork,0,0,width,height);
    ctx.globalAlpha=scene.illumination*.85;
    ctx.drawImage(energy,0,0,width,height);
    ctx.globalAlpha=1;ctx.globalCompositeOperation='source-over';
  }
  function paintFilaments(filaments){
    if(!bloomReady||!bloomMaskCtx||!filaments.length)return;
    const mw=bloomMask.width,mh=bloomMask.height,count=width<700?28:56;
    bloomMaskCtx.setTransform(1,0,0,1,0,0);
    bloomMaskCtx.globalAlpha=1;bloomMaskCtx.globalCompositeOperation='source-over';
    bloomMaskCtx.clearRect(0,0,mw,mh);
    for(const f of filaments.slice(0,count)){
      if(!f.opacity)continue;
      for(let step=1;step<=5;step++){
        const along=step/6,progress=f.start+(f.end-f.start)*along;
        if(progress<=0||progress>=1)continue;
        const p=fiberPoint(f.pathIndex,progress),angle=p.angle;
        bloomMaskCtx.setTransform(mw/2048,0,0,mh/1158,0,0);
        bloomMaskCtx.translate(p.x*2048,p.y*1158);bloomMaskCtx.rotate(angle);
        bloomMaskCtx.globalAlpha=f.opacity*p.strength*Math.sin(Math.PI*along)**2;
        bloomMaskCtx.drawImage(light,-45,-f.spread,90,f.spread*2);
      }
    }
    // Mask already-blurred source emission, never a colored vector stroke.
    bloomMaskCtx.setTransform(1,0,0,1,0,0);bloomMaskCtx.globalAlpha=1;
    bloomMaskCtx.globalCompositeOperation='source-in';
    bloomMaskCtx.drawImage(bloomSource,0,0,mw,mh);
    ctx.globalCompositeOperation='lighter';ctx.globalAlpha=1;
    ctx.drawImage(bloomMask,0,0,width,height);
    ctx.globalCompositeOperation='source-over';ctx.globalAlpha=1;
  }
  function paint(time,workActivity){
    if(!ready||!active||!width||!height)return;
    const still=reducedMotion, scene=sample(time,still?0:workActivity);
    ctx.setTransform(pixelRatio,0,0,pixelRatio,0,0);
    ctx.clearRect(0,0,width,height);
    if(!still){
      illuminate(scene);
      paintFilaments(scene.filaments);
      for(let i=0;i<Math.min(beadCount,scene.beads.length);i++){
        const b=scene.beads[i],x=b.x*width,y=b.y*height;
        const haloRadius=b.haloRadius*beadScale,coreRadius=b.coreRadius*beadScale;
        const glow=ctx.createRadialGradient(x,y,0,x,y,haloRadius);
        glow.addColorStop(0,'#c6afff');glow.addColorStop(.45,'#9871e1');
        glow.addColorStop(1,'rgba(137,100,225,0)');
        ctx.fillStyle=glow;ctx.globalAlpha=b.opacity*.48;
        ctx.beginPath();ctx.arc(x,y,haloRadius,0,Math.PI*2);ctx.fill();
        ctx.fillStyle='#e4dfff';ctx.globalAlpha=b.opacity;
        ctx.beginPath();ctx.arc(x,y,coreRadius,0,Math.PI*2);ctx.fill();
      }
      ctx.globalAlpha=1;
    }
    needsPaint=false;frames++;
  }
  function stop(){
    if(raf)cancelAnimationFrame(raf);
    raf=0;running=false;lastStamp=null;lastPaint=null;host.dataset.running='false';
  }
  function frame(stamp){
    raf=0;
    if(!running||destroyed)return;
    // Rendering also observes the cached preference, so a queued frame cannot
    // draw after a preference or visibility change stopped the controller.
    if(!eligible()||document.hidden||reducedMotion){sync();return;}
    const delta=lastStamp===null?0:Math.max(0,stamp-lastStamp);
    lastStamp=stamp;
    const step=Math.min(delta,80)/(aiWorking?160:200);
    activity=aiWorking?Math.min(1,activity+step):Math.max(0,activity-step);
    // A sleeping or stalled renderer does not teleport lights along the path.
    elapsedMs+=Math.min(delta,80)*activity*8;
    if(lastPaint===null||stamp-lastPaint>=1000/30){paint(elapsedMs,activity);lastPaint=stamp;}
    raf=requestAnimationFrame(frame);
  }
  function eligible(){
    return root.classList.contains('dream-design')&&root.classList.contains('companion')&&
      root.dataset.dreamView==='chat'&&root.dataset.atmosphere!=='quiet';
  }
  function sync(){
    if(destroyed)return;
    const wasActive=active;
    active=ready&&eligible()&&width>0&&height>0;
    if(active!==wasActive)needsPaint=true;
    host.hidden=!active;
    // Idle keeps the last positions without scheduling animation frames.
    if(!aiWorking)activity=0;
    const shouldRun=active&&!!guides&&aiWorking&&!document.hidden&&!reducedMotion&&!manual;
    if(!shouldRun){
      const wasRunning=running;stop();
      if(active&&!document.hidden&&(wasRunning||needsPaint))paint(elapsedMs,activity);
    }else if(!running){running=true;host.dataset.running='true';raf=requestAnimationFrame(frame);}
  }
  function resize(entry){
    // Read geometry only in observer setup/callback, never in an animation frame.
    const box=entry||split.getBoundingClientRect();
    width=box.width>0?box.width+8:0;height=box.height>0?box.height+8:0;
    pixelRatio=width&&height?Math.min(window.devicePixelRatio||1,1.5,Math.sqrt(2400000/(width*height))):1;
    beadCount=width<700?beadCapacity/2:beadCapacity;beadScale=Math.min(width/2048,height/1158);
    needsPaint=true;
    canvas.width=Math.max(1,Math.round(width*pixelRatio));
    canvas.height=Math.max(1,Math.round(height*pixelRatio));
    // The masked light layer needs less resolution than the sharp bead cores.
    const energyRatio=width&&height?Math.min(pixelRatio,Math.sqrt(600000/(width*height))):1;
    energy.width=Math.max(1,Math.floor(width*energyRatio));
    energy.height=Math.max(1,Math.floor(height*energyRatio));
    bloomMask.width=energy.width;bloomMask.height=energy.height;
    sync();if(needsPaint&&active&&!document.hidden)paint(elapsedMs,activity);
  }
  function promptSent(){
    if(destroyed||!eligible()||document.hidden||reducedMotion)return;
    burstCount++;
  }
  function workState(event){
    if(destroyed)return;
    const working=event.detail?.working===true;
    if(aiWorking!==working)needsPaint=true;
    aiWorking=working;sync();
  }
  const rootObserver=new MutationObserver(sync);
  rootObserver.observe(root,{attributes:true,attributeFilter:['class','data-dream-view','data-atmosphere']});
  const welcome=document.getElementById('studio-interactions-empty');
  const welcomeObserver=new MutationObserver(sync);
  if(welcome)welcomeObserver.observe(welcome,{attributes:true,attributeFilter:['hidden']});
  const stream=document.getElementById('stream');
  if(stream)welcomeObserver.observe(stream,{childList:true});
  const resizeObserver=typeof ResizeObserver==='function'?new ResizeObserver(entries=>resize(entries[0].contentRect)):null;
  if(resizeObserver)resizeObserver.observe(split);
  else window.addEventListener('resize',onResize);
  function onResize(){resize();}
  function onPageHide(){stop();}
  document.addEventListener('visibilitychange',sync);
  window.addEventListener('dream:prompt-sent',promptSent);
  window.addEventListener('dream:work-state',workState);
  function motionChanged(event){reducedMotion=event.matches;needsPaint=true;sync();}
  reducedQuery.addEventListener('change',motionChanged);
  window.addEventListener('pagehide',onPageHide);
  window.addEventListener('pageshow',sync);
  const api={
    sample,
    seek(timeMs,workActivity=0){manual=true;stop();elapsedMs=Math.max(0,Number(timeMs)||0);activity=clamp(Number(workActivity)||0,0,1);paint(elapsedMs,activity);return sample(elapsedMs,activity);},
    resume(){manual=false;needsPaint=true;sync();if(needsPaint&&active&&!document.hidden)paint(elapsedMs,activity);},
    snapshot(){return {ready,active,running,manual,reduced:reducedMotion,
      quiet:root.dataset.atmosphere==='quiet',frames,elapsedMs,activity,aiWorking,
      burstCount,width,height,pixelRatio,beadCount,beadScale,
      imageAligned:!!guides,pathCount:guides?.length||0,pathGroups,rejectedPaths,sourceWidth,sourceHeight,bloomReady,bloomPixels:bloomMask.width*bloomMask.height,
      bloomSourcePixels:bloomSource.width*bloomSource.height,energyPixels:energy.width*energy.height,illumination:reducedMotion||!guides?0:activity,beadSpeed:activity*16*beadTravelMultiplier};},
    destroy(){
      if(destroyed)return;destroyed=true;stop();rootObserver.disconnect();welcomeObserver.disconnect();resizeObserver?.disconnect();
      document.removeEventListener('visibilitychange',sync);window.removeEventListener('dream:prompt-sent',promptSent);
      window.removeEventListener('dream:work-state',workState);
      reducedQuery.removeEventListener('change',motionChanged);window.removeEventListener('resize',onResize);
      window.removeEventListener('pagehide',onPageHide);window.removeEventListener('pageshow',sync);
      artwork.onload=null;artwork.onerror=null;host.remove();split.classList.remove('dream-fibers-ready');delete window.DreamFibers;
    }
  };
  window.DreamFibers=api;
  artwork.onload=()=>{prepareGuides();ready=true;split.classList.add('dream-fibers-ready');resize();};
  artwork.onerror=()=>{ready=false;split.classList.remove('dream-fibers-ready');sync();};
  artwork.src=source;
})();
