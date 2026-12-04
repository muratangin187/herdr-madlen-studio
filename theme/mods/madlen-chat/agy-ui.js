import { div } from 'gpui-kit';
import { h_flex, v_flex, Textarea, TextareaState, TextView } from 'gpui-base';
import { appHome, exec } from 'herdr';

export async function launchAntigravity(machine, executable, resume, probe=false) {
  const r=await exec('/usr/bin/python3',[
    `${appHome()}/mods/madlen-chat/bridge.py`,'--launch-antigravity',
    ...(machine?['--machine',machine]:[]),
    '--executable',executable??'agy',...(resume?['--resume',resume]:[]),...(probe?['--probe']:[]),
  ],{timeout:26000});
  const result=JSON.parse(r.stdout);
  if(probe)return result.executable??null;
  if(!result.argv)throw new Error(result.error??'Antigravity başlatılamadı.');
  return result.argv;
}

export async function antigravityAction(terminal,session,process,action) {
  const r=await exec('/usr/bin/python3',[
    `${appHome()}/mods/madlen-chat/bridge.py`,'--terminal',terminal,'--session',session,
    '--process',process,'--antigravity-action',JSON.stringify(action),
  ],{timeout:27000});
  return JSON.parse(r.stdout);
}

export function formSubmission(fields,values) {
  return Object.fromEntries(fields.flatMap(field=>{
    const value=values[field.key];
    if(value===undefined||value===null||Array.isArray(value)&&!value.length||typeof value==='string'&&!value.trim())return [];
    if(!field.options.length&&['integer','number'].includes(field.kind)){
      const numeric=Number(value);
      if(!Number.isFinite(numeric)||field.kind==='integer'&&!Number.isInteger(numeric))throw new Error(field.title+' için geçerli bir sayı girin.');
      return [[field.key,numeric]];
    }
    return [[field.key,value]];
  }));
}

export class AntigravityCards {
  constructor(chat) {
    this.chat=chat;
    this.drafts=new Map();
    this.inFlight=new Set();
    this.handled=new Set();
  }

  scope(terminal=this.chat.target?.terminal,data=this.chat.data) {
    return JSON.stringify([terminal,data?.process_key,data?.session]);
  }

  draft(key) {
    if(!this.drafts.has(key)){
      this.drafts.set(key,{values:Object.create(null),editors:new Map()});

    }
    return this.drafts.get(key);
  }

  prepare(terminal,data) {
    if(data.kind!=='antigravity')return;
    const scope=this.scope(terminal,data);
    while(this.drafts.size>64){
      const key=this.drafts.keys().next().value;
      for(const editor of this.drafts.get(key).editors.values())editor.release();
      this.drafts.delete(key);
    }
    for(const prompt of data.requests??[]){
      for(const field of prompt.fields??[]){
        if(!field.options.length)this.prepareEditor(this.draft(scope+prompt.fingerprint),field.key,
          field.kind==='string'?'Yanıtınızı yazın…':'Sayı girin…');
      }
    }
    for(const item of data.messages){
      if(item.role==='artifact'&&!item.decision)this.prepareEditor(this.draft(scope+'agy-artifact-'+item.id),'feedback','İnceleme notu…');
    }
  }

  prepareEditor(draft,key,placeholder) {
    if(draft.editors.has(key))return;
    const input=TextareaState.new({placeholder,rows:1});
    input.set_auto_grow(1,4);
    input.set_soft_wrap(true);
    draft.editors.set(key,input);
  }

  editor(draft,key,t) {
    const input=draft.editors.get(key);
    return input?div().px(8).py(3).rounded(6).border(1).border_color(t.input).bg(t.background)
      .child(Textarea.new(input).w_full().min_w(0).text_size(13)):div();
  }

  action(id,label,run,enabled,primary=false) {
    return this.chat.button(id,label,cx=>{if(enabled)run(cx);},enabled&&primary)
      .when(!enabled,e=>e.opacity(0.65));
  }

  asyncAction(scope,key,action,cx,{once=false}={}) {
    const chat=this.chat,target=chat.target,data=chat.data;
    const uid=scope+key;
    if(chat.readOnly||!target||!data||data.cached||chat.error||this.scope()!==scope||
       chat.currentTarget()?.terminal!==target.terminal||this.inFlight.has(scope)||this.handled.has(uid))return;
    chat.sendError='';
    this.inFlight.add(scope);
    cx.notify();
    cx.spawn(async cx=>{
      const active=()=>this.scope()===scope&&chat.currentTarget()?.terminal===target.terminal;
      try{
        const result=await antigravityAction(target.terminal,data.session,data.process_key,action);
        if(!result.ok){
          if(once&&result.delivery!=='not_sent')this.rememberHandled(uid);
          if(active())chat.sendError=result.error??'Antigravity işlemi doğrulanamadı.';
        }else if(once)this.rememberHandled(uid);
      }catch(_error){
        if(once)this.rememberHandled(uid);
        if(active())chat.sendError='İşlemin sonucu doğrulanamadı. Oturum güncelleniyor.';
      }finally{
        this.inFlight.delete(scope);
        if(active())chat.refresh(cx,true);
        cx.notify();
      }
    });
  }

  rememberHandled(id) {
    this.handled.add(id);
    if(this.handled.size>128)this.handled.delete(this.handled.values().next().value);
  }

  ready(scope,key) {
    return !this.chat.readOnly&&!this.chat.data?.cached&&!this.chat.error&&!this.inFlight.has(scope)&&!this.handled.has(scope+key);
  }

  panel(id,title,t) {
    return v_flex().id(id).flex_none().w_full().max_w(this.chat.columnWidth()).p(14).gap(9)
      .rounded(12).border(1).border_color(t.border).bg(t.surface)
      .child(div().font_semibold().text_color(t.foreground).child(title));
  }

  preview(id,text,t,mono=false) {
    const open=Boolean(this.chat.expanded[id]);
    return v_flex().gap(7)
      .child(this.chat.button(id,open?'▾ Ayrıntıları gizle':'▸ Ayrıntıları göster',cx=>{
        this.chat.follow=false;
        this.chat.expanded[id]=!open;
        cx.notify();
      }))
      .when(open,e=>e.child(mono
        ?div().max_h(340).overflow_y_scrollbar().p(8).bg(t.background).font_family(this.chat.mono()).text_size(12).child(text)
        :div().max_h(340).overflow_y_scrollbar().p(8).bg(t.background).child(TextView.markdown(id+'-text',text).raw_html(false).selectable(true))));
  }

  request(p,t) {
    const scope=this.scope(), key=p.fingerprint, id=`agy-request-${key}`;
    const draft=this.draft(scope+key), enabled=this.ready(scope,key);
    const answer=(choice,cx,value)=>this.asyncAction(scope,key,{action:'answer',fingerprint:key,choice,value},cx,{once:true});
    const type=p.kind==='review'?'Değişiklik onayı':p.kind==='permission'?'İzin isteği':'Antigravity soruyor';
    const card=this.panel(id,type,t).child(div().text_size(13).text_color(t.muted).child(p.title));
    if(p.kind==='permission'||p.kind==='review'){
      return card
        .when(Boolean(p.artifact?.text),e=>e.child(this.preview(id+'-artifact',p.artifact.text,t)))
        .when(Boolean(p.detail),e=>e.child(this.preview(id+'-detail',p.detail,t,true)))
        .child(h_flex().gap(6).flex_wrap().children(p.options.map((option,index)=>
          this.action(`${id}-option-${index}`,option.label,cx=>answer('select',cx,option.key),enabled))));
    }
    return card
      .when(Boolean(p.detail),e=>e.child(div().text_color(t.muted).child(p.detail)))
      .children((p.fields??[]).map((field,index)=>this.field(draft,field,`${id}-field-${index}`,t,enabled)))
      .child(h_flex().gap(6).flex_wrap()
        .when(p.kind==='form',e=>e.child(this.action(id+'-answer','Yanıtı gönder',cx=>{
          try{
            const values=Object.assign(Object.create(null),draft.values);
            for(const [key,input] of draft.editors)values[key]=input.value();
            answer('accept',cx,formSubmission(p.fields,values));
          }catch(e){this.chat.sendError=String(e.message??e);cx.notify();}
        },enabled,true)))
        .child(this.action(id+'-decline','Atla',cx=>answer('decline',cx),enabled))
        .child(this.action(id+'-cancel','İptal',cx=>answer('cancel',cx),enabled)));
  }

  field(draft,field,id,t,enabled) {
    const {key,options}=field,value=draft.values[key];
    const multiple=field.kind==='array';
    const selected=option=>multiple?(value??[]).includes(option.value):value===option.value;
    const change=(option,cx)=>{
      if(multiple){
        draft.values[key]=selected(option)?(value??[]).filter(v=>v!==option.value):[...(value??[]),option.value];
      }else{
        draft.values[key]=!field.required&&selected(option)?undefined:option.value;
      }
      cx.notify();
    };
    return v_flex().id(id).gap(6)
      .child(div().text_size(13).child(field.title+(field.required?' *':'')))
      .when(Boolean(field.description),e=>e.child(div().text_size(12).text_color(t.dim).child(field.description)))
      .child(options.length
        ?h_flex().gap(5).flex_wrap().children(options.map((option,i)=>this.action(
          `${id}-${i}`,(selected(option)?'✓ ':'')+option.label,cx=>change(option,cx),enabled,selected(option))))
        :this.editor(draft,key,t));
  }

  artifact(item,t) {
    const scope=this.scope(), id='agy-artifact-'+item.id;
    const draft=this.draft(scope+id);
    const enabled=this.ready(scope,id)&&['idle','done'].includes(this.chat.data?.status)&&!item.decision;
    const submit=(choice,cx)=>{
      const note=draft.editors.get('feedback')?.value().trim()??'';
      if(choice==='revise'&&!note){this.chat.sendError='Düzeltme isteğinizi yazın.';cx.notify();return;}
      this.asyncAction(scope,id,{action:'review',artifact:item.id,choice,note},cx,{once:true});
    };
    return this.panel(id,'Plan ve çıktı incelemesi',t)
      .child(div().text_color(t.muted).child(item.title))
      .child(this.chat.markdown(id+'-path',`<${item.path}>`,item.id))
      .when(Boolean(item.text),e=>e.child(this.preview(id+'-preview',item.text,t)))
      .when(Boolean(item.decision),e=>e.child(div().text_size(12).text_color(t.muted).child(item.decision+(item.feedback?' · '+item.feedback:''))))
      .when(!item.decision,e=>e.child(this.editor(draft,'feedback',t))
        .child(h_flex().gap(6).flex_wrap()
          .child(this.action(id+'-approve','Onayı gönder',cx=>submit('approve',cx),enabled,true))
          .child(this.action(id+'-revise','Düzeltme iste',cx=>submit('revise',cx),enabled))));
  }

  settings(data,t) {
    const scope=this.scope(), ready=this.ready(scope,'settings')&&['idle','done'].includes(data.status);
    return this.panel('agy-settings','Antigravity oturumu',t)
      .child(div().text_color(t.muted).text_size(11).child(data.session))
      .children((data.config??[]).map(option=>v_flex().gap(4)
        .child(div().text_size(12).child(option.name))
        .child(h_flex().gap(5).flex_wrap().children((option.options??[]).flatMap(o=>o.options??[o]).map((o,i)=>
          this.action(`agy-setting-${option.id}-${i}`,(o.value===option.currentValue?'✓ ':'')+o.name,cx=>
            this.asyncAction(scope,'settings',{action:'config',option:option.id,value:o.value},cx),ready&&o.value!==option.currentValue))))))
      .when(Boolean(data.plan?.length),e=>e.child(v_flex().gap(4).children(data.plan.map(row=>
        div().text_size(12).text_color(t.muted).child((row.status==='completed'?'✓ ':row.status==='in_progress'?'→ ':'○ ')+row.content)))))
      .when(Boolean(data.commands?.length),e=>e.child(h_flex().gap(5).flex_wrap().children(data.commands.map((command,i)=>
        this.action(`agy-command-${i}`,`/${command.name}`,cx=>{
          const previous=this.chat.input.value().trim();
          if(!previous||previous.startsWith('/')){
            this.chat.input.set_value(`/${command.name} `);
            this.chat.input.focus();
          }else{
            this.chat.sendError='Komutu seçmeden önce mevcut taslağı temizleyin.';
            cx.notify();
          }
        },ready).tooltip(command.description??'')))));
  }
}
