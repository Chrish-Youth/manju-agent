/* Pure time geometry shared by the filmstrip and its focused regression tests. */
"use strict";
const TimelineMath=(()=>{
  const clamp=(value,min,max)=>Math.max(min,Math.min(max,Number.isFinite(value)?value:min));
  function duration(shot){const actual=Number(shot.clip_duration),planned=Number(shot.estimated_duration_seconds);return Number.isFinite(actual)&&actual>0?actual:Number.isFinite(planned)&&planned>0?planned:0;}
  function layout(shots,scale=48,viewport=0){
    let total=0;const items=shots.map((shot,index)=>{const seconds=duration(shot),start=total;total+=seconds;return {index,start,end:total,duration:seconds};});
    const fitted=total>0?Math.max(1,viewport)/total:48;
    // Fill spare space for short films without shrinking longer sequences below 48 px/s.
    const pixelsPerSecond=scale==="auto"?Math.max(48,fitted):scale==="fit"?fitted:clamp(Number(scale),1,384);
    return {items,total,pixelsPerSecond,width:total*pixelsPerSecond};
  }
  function locate(items,seconds){
    if(!items.length)return null;const total=items[items.length-1].end,t=clamp(Number(seconds),0,total);
    const item=items.find(row=>t<row.end)||items[items.length-1];return {...item,offset:clamp(t-item.start,0,item.duration),time:t};
  }
  // A player can round a seek back across the cut. Only explicit shot jumps
  // aim inside the clip. Playback, scrubbing and the first frame stay exact.
  function shotSeekTime(row){return row.start+(row.start>0?Math.min(.05,row.duration/4):0);}
  function ticks(total,scale){
    const steps=[.1,.2,.5,1,2,5,10,15,30,60,120,300,600];
    const step=steps.find(value=>value*scale>=64&&total/value<=400)||600;
    const marks=[];for(let i=0;i*step<total-1e-7;i++)marks.push({time:i*step,major:true});
    if(step*scale/5>=10)for(let i=1;i*step/5<total-1e-7;i++)if(i%5)marks.push({time:i*step/5,major:false});
    marks.push({time:total,major:true,end:true});return marks.sort((a,b)=>a.time-b.time);
  }
  function format(seconds,tenths=false){const units=Math.round(Math.max(0,Number(seconds)||0)*(tenths?10:1)),whole=tenths?Math.floor(units/10):units;return `${String(Math.floor(whole/60)).padStart(2,"0")}:${String(whole%60).padStart(2,"0")}${tenths?"."+units%10:""}`;}
  return {clamp,duration,layout,locate,shotSeekTime,ticks,format};
})();
if(typeof module!=="undefined"&&module.exports)module.exports=TimelineMath;
