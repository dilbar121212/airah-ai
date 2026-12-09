import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Sparkles, Plus, Send, Mic, Volume2, Copy, RefreshCw, Square, Trash2, Menu, Globe, Music, Newspaper, CloudSun, Play, Pause, Search } from "lucide-react";
import { detectLang, voiceFor, stopAudio, setCurrent } from "./lang";

const LANGS = [{ id: "auto", name: "Auto detect" }, { id: "ur", name: "اردو" },
  { id: "en", name: "English" }, { id: "ar", name: "العربية" }, { id: "hi", name: "हिन्दी" }];
const KEY = "airah.chats.v1";
const uid = () => Math.random().toString(36).slice(2, 10);
type Msg = { role: "user" | "assistant"; text: string; error?: boolean };
type Chat = { id: string; title: string; messages: Msg[] };
const load = (): Chat[] => { try { return JSON.parse(localStorage.getItem(KEY) || "[]") || []; } catch { return []; } };
const save = (c: Chat[]) => { try { localStorage.setItem(KEY, JSON.stringify(c.slice(0, 50))); } catch { /* ignore */ } };
const ERR = "Sorry, I could not answer right now. Please try again.";
const RATE = "Too many requests. Please wait a minute and try again.";

/* --- Restored features (Dec 2026): the old v1.16 app's Music, News, Weather + native voice --- */
type Tab = "chat" | "music" | "news" | "weather";
type Station = { stationuuid: string; name: string; url_resolved?: string; url?: string; country?: string };
type Song = { trackId: number; trackName: string; artistName: string; artworkUrl100?: string; previewUrl?: string };
type NewsItem = { title_ur?: string; title_en?: string; title?: string; summary_ur?: string; desc?: string; link: string; time?: string; source?: string };
type Cond = { emoji?: string; roman?: string; en?: string };
type WxData = { city: string; country?: string; current: { temp?: number; feels_like?: number; humidity?: number; wind?: number; rain_prob?: number; condition: Cond }; hourly: Array<{ time?: string; temp?: number; rain_prob?: number; condition: Cond }>; daily: Array<{ date?: string; max?: number; min?: number; rain_prob?: number; condition: Cond }> };
type PhoneSong = { key?: string; title: string; artist?: string; album?: string; dur?: number; uri?: string };

const RADIO_CATS = [
  { id: "pakistan", label: "Pakistan", tag: "pakistani" },
  { id: "urdu", label: "Urdu", tag: "urdu" },
  { id: "bollywood", label: "Bollywood", tag: "bollywood" },
  { id: "english", label: "English", tag: "english" },
  { id: "lofi", label: "Lofi", tag: "lofi" },
  { id: "quran", label: "Quran", tag: "quran" },
];
const NEWS_CATS = [
  { id: "pakistan", label: "Pakistan" },
  { id: "world", label: "World" },
  { id: "business", label: "Business" },
  { id: "sports", label: "Sports" },
  { id: "technology", label: "Technology" },
  { id: "local", label: "Local" },
];
const WX_CITIES = ["Karachi", "Lahore", "Islamabad", "Rawalpindi", "Faisalabad", "Multan", "Peshawar", "Quetta"];
const MUSIC_APPS = [
  { id: "soundcloud", label: "SoundCloud", url: (q: string) => `https://soundcloud.com/search?q=${encodeURIComponent(q)}` },
  { id: "spotify", label: "Spotify", url: (q: string) => `https://open.spotify.com/search/${encodeURIComponent(q)}` },
  { id: "ytmusic", label: "YT Music", url: (q: string) => `https://music.youtube.com/search?q=${encodeURIComponent(q)}` },
  { id: "jiosaavn", label: "JioSaavn", url: (q: string) => `https://www.jiosaavn.com/search/song/${encodeURIComponent(q)}` },
];

export default function AirahChat() {
  const [chats, setChats] = useState<Chat[]>(load);
  const [cid, setCid] = useState<string | null>(() => load()[0]?.id || null);
  const [text, setText] = useState("");
  const [lang, setLang] = useState("auto");
  const [busy, setBusy] = useState(false);
  const [listening, setListening] = useState(false);
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState("");
  const ctl = useRef<AbortController | null>(null);
  const end = useRef<HTMLDivElement | null>(null);
  const msgs = chats.find((c) => c.id === cid)?.messages || [];

  /* Refs keep the latest values for the native-bridge callbacks (registered once). */
  const chatsRef = useRef(chats); chatsRef.current = chats;
  const cidRef = useRef(cid); cidRef.current = cid;
  const langRef = useRef(lang); langRef.current = lang;
  const busyRef = useRef(false);
  const voiceSent = useRef(false);
  const audioRef = useRef<HTMLAudioElement | null>(null);

  const [tab, setTab] = useState<Tab>("chat");
  const [voiceGender, setVoiceGender] = useState<"female" | "male">(() => (localStorage.getItem("airah_voice") === "male" ? "male" : "female"));
  const [radioCat, setRadioCat] = useState("pakistan");
  const [stations, setStations] = useState<Station[]>([]);
  const [radioLoading, setRadioLoading] = useState(false);
  const [musicMode, setMusicMode] = useState<"radio" | "songs" | "phone">("radio");
  const [songQ, setSongQ] = useState("");
  const [songs, setSongs] = useState<Song[]>([]);
  const [songLoading, setSongLoading] = useState(false);
  const [playing, setPlaying] = useState<{ name: string; url: string } | null>(null);
  const [isPlaying, setIsPlaying] = useState(false);
  const [phoneSongs, setPhoneSongs] = useState<PhoneSong[]>([]);
  const [phoneLoading, setPhoneLoading] = useState(false);
  const [newsCat, setNewsCat] = useState("pakistan");
  const [newsItems, setNewsItems] = useState<NewsItem[]>([]);
  const [newsLoading, setNewsLoading] = useState(false);
  const [newsErr, setNewsErr] = useState("");
  const [city, setCity] = useState("Karachi");
  const [wx, setWx] = useState<WxData | null>(null);
  const [wxLoading, setWxLoading] = useState(false);
  const [wxErr, setWxErr] = useState("");

  const hasNative = typeof window !== "undefined" && !!(window as any).AirahNative;

  useEffect(() => save(chats), [chats]);
  useEffect(() => { end.current?.scrollIntoView({ behavior: "smooth" }); }, [msgs.length, msgs[msgs.length - 1]?.text]);
  useEffect(() => { if (note) { const t = setTimeout(() => setNote(""), 3500); return () => clearTimeout(t); } }, [note]);
  useEffect(() => { document.documentElement.lang = lang === "auto" ? "en" : lang; }, [lang]);
  useEffect(() => { try { localStorage.setItem("airah_voice", voiceGender); } catch { /* ignore */ } }, [voiceGender]);

  /* Native bridge callbacks (APK WebView): voice result + local songs. */
  useEffect(() => {
    const w = window as any;
    w.__airahVoiceResult = (t: string) => { setListening(false); if (t && t.trim()) { setText(t.trim()); voiceSent.current = true; send(t.trim()); } };
    w.__airahVoiceError = () => { setListening(false); setNote("Suna nahi — dobara mic dabao."); };
    w.__airahLocalSongsResult = (json: any) => { setPhoneLoading(false); try { const arr = typeof json === "string" ? JSON.parse(json) : json; setPhoneSongs(Array.isArray(arr) ? arr : []); } catch { setPhoneSongs([]); } };
    w.__airahLocalSongsError = () => { setPhoneLoading(false); setNote("Phone songs load nahi hue."); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /* Lazy-load feature data when its tab is first opened. */
  useEffect(() => {
    if (tab === "news" && !newsItems.length && !newsLoading) loadNews(newsCat);
    if (tab === "weather" && !wx && !wxLoading) loadWeather(city);
    if (tab === "music" && musicMode === "radio" && !stations.length && !radioLoading) loadRadio(radioCat);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab]);

  const patch = (id: string, fn: (m: Msg[]) => Msg[]) => setChats((cs) => cs.map((c) => (c.id === id ? { ...c, messages: fn(c.messages) } : c)));

  async function ask(id: string, history: { role: "user" | "assistant"; content: string }[]) {
    setBusy(true); busyRef.current = true;
    ctl.current = new AbortController();
    patch(id, (m) => [...m, { role: "assistant", text: "" }]);
    const set = (t: string, error?: boolean) => patch(id, (m) => m.map((x, i) => (i === m.length - 1 ? { ...x, text: t, error } : x)));
    const body = JSON.stringify({
      message: history[history.length - 1].content, language: langRef.current,
      history: history.slice(0, -1).slice(-20),
    });
    const opt: RequestInit = { method: "POST", headers: { "Content-Type": "application/json" }, body, signal: ctl.current.signal };
    let acc = "";
    let spoke = false;
    try {
      const r = await fetch("/api/chat/stream", opt);
      if (r.status === 429) { set(RATE, true); return; }
      if (r.ok && r.body) {
        const rd = r.body.getReader(), dec = new TextDecoder();
        for (;;) {
          const { done, value } = await rd.read();
          if (done) break;
          acc += dec.decode(value, { stream: true });
          set(acc);
        }
        if (!acc) throw new Error("empty");
      } else {
        const r2 = await fetch("/api/chat", opt);
        if (r2.status === 429) { set(RATE, true); return; }
        const j = await r2.json();
        if (!r2.ok) throw new Error("failed");
        acc = j.answer;
        set(acc);
      }
      if (voiceSent.current) { voiceSent.current = false; spoke = true; }
    } catch (e) {
      const name = e instanceof Error ? e.name : "";
      if (name !== "AbortError") set(acc || ERR, !acc);   // raw backend errors are never shown
    } finally {
      setBusy(false); busyRef.current = false;
      if (spoke && acc) speak(acc);
    }
  }

  function send(raw?: string) {
    const q = (raw ?? text).trim();
    if (!q || busyRef.current) return;
    let id = cidRef.current;
    if (!id) { id = uid(); setChats((cs) => [{ id: id as string, title: q.slice(0, 40), messages: [] }, ...cs]); setCid(id); }
    const hist: Msg[] = [...(chatsRef.current.find((c) => c.id === id)?.messages || []), { role: "user", text: q }];
    patch(id, () => hist);
    setText("");
    ask(id, hist.filter((m) => !m.error).map((m) => ({ role: m.role, content: m.text })));
  }

  function regenerate() {
    if (busy || !cid) return;
    const hist = msgs.slice(0, -1);
    patch(cid, () => hist);
    ask(cid, hist.filter((m) => !m.error).map((m) => ({ role: m.role, content: m.text })));
  }

  /* TTS voice: female = Uzma/Aria (as before); male = Asad/Guy (old app's voices). */
  const ttsVoice = (l: string) => {
    if (voiceGender === "male") {
      if (l === "en") return "en-US-GuyNeural";
      if (l === "ur" || l === "roman-ur") return "ur-PK-AsadNeural";
    }
    return voiceFor(l);
  };

  async function speak(t: string) {
    const l = detectLang(t);
    stopAudio();
    const a = audioRef.current; if (a) { try { a.pause(); } catch { /* ignore */ } setIsPlaying(false); }
    try {
      const r = await fetch("/api/tts", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: t.slice(0, 1500), language: l, voice: ttsVoice(l) }) });
      if (r.ok) {
        const url = URL.createObjectURL(await r.blob());
        const audio = new Audio(url); audio.onended = () => URL.revokeObjectURL(url);
        setCurrent(audio);
        await audio.play(); return;
      }
    } catch { /* fall through to browser TTS */ }
    if ("speechSynthesis" in window) {
      const u = new SpeechSynthesisUtterance(t);
      u.lang = { ur: "ur-PK", "roman-ur": "ur-PK", hi: "hi-IN", ar: "ar-SA" }[l] || "en-US";
      const v = speechSynthesis.getVoices().find((x) => x.lang?.toLowerCase().startsWith(u.lang.slice(0, 2).toLowerCase()));
      if (!v && u.lang !== "en-US") { setNote("No voice for this language on your device."); return; }
      if (v) u.voice = v;
      speechSynthesis.speak(u);
    } else setNote("Read aloud is not supported on this device.");
  }

  function mic() {
    const langCode = { ur: "ur-PK", ar: "ar-SA", hi: "hi-IN" }[lang] || "en-US";
    const nb = (window as any).AirahNative;
    if (nb && nb.startVoice) {
      setListening(true);
      try { nb.startVoice(langCode); return; } catch { /* fall through to browser voice */ }
    }
    const SR = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition;
    if (!SR) { setNote("Voice input works in Chrome or Edge. You can type instead."); return; }
    const r = new SR();
    r.lang = langCode;
    r.onstart = () => setListening(true);
    r.onend = r.onerror = () => setListening(false);
    r.onresult = (e: any) => { const t = e.results[0][0].transcript; voiceSent.current = true; send(t); };
    r.start();
  }

  /* --- Music: live radio (radio-browser, same API as the old app), songs (iTunes previews), phone songs (native) --- */
  async function loadRadio(cat: string) {
    setRadioCat(cat); setRadioLoading(true);
    try {
      const tag = RADIO_CATS.find((c) => c.id === cat)?.tag || cat;
      const r = await fetch(`https://de1.api.radio-browser.info/json/stations/search?hidebroken=true&order=clickcount&reverse=true&tag=${encodeURIComponent(tag)}&limit=30`);
      if (!r.ok) throw new Error("radio failed");
      const j = await r.json();
      setStations(Array.isArray(j) ? j.filter((s: any) => s.url_resolved || s.url) : []);
    } catch { setStations([]); setNote("Radio stations load nahi hue."); }
    finally { setRadioLoading(false); }
  }

  async function searchSongs(q: string) {
    const query = q.trim(); if (!query) return;
    setSongLoading(true);
    try {
      const r = await fetch(`https://itunes.apple.com/search?term=${encodeURIComponent(query)}&media=music&entity=song&limit=20&country=PK`);
      if (!r.ok) throw new Error("songs failed");
      const j = await r.json();
      setSongs(Array.isArray(j.results) ? j.results : []);
    } catch { setSongs([]); setNote("Songs search nahi hui."); }
    finally { setSongLoading(false); }
  }

  function playUrl(name: string, url: string) {
    const a = audioRef.current; if (!a) return;
    stopAudio();
    if (playing?.url === url) {
      if (isPlaying) { a.pause(); } else { a.play().catch((e: any) => { if (e?.name !== "AbortError") setNote("Audio play nahi hua."); }); }
      return;
    }
    setPlaying({ name, url });
    a.src = url;
    a.play().then(() => setIsPlaying(true)).catch((e: any) => { if (e?.name !== "AbortError") setNote("Audio play nahi hua."); });
  }

  function stopPlayback() {
    const a = audioRef.current; if (a) { try { a.pause(); a.removeAttribute("src"); a.load(); } catch { /* ignore */ } }
    setPlaying(null); setIsPlaying(false);
  }

  function loadPhoneSongs() {
    const nb = (window as any).AirahNative;
    if (!nb || !nb.getLocalSongs) { setNote("Phone songs sirf app mein milte hain."); return; }
    setPhoneLoading(true);
    try { nb.getLocalSongs(); } catch { setPhoneLoading(false); setNote("Phone songs load nahi hue."); }
  }

  function playPhoneSong(i: number) {
    const nb = (window as any).AirahNative;
    if (!nb || !nb.playMusic || !phoneSongs[i]) return;
    try { nb.playMusic(JSON.stringify(phoneSongs), i); setNote("Playing: " + phoneSongs[i].title); } catch { /* ignore */ }
  }

  /* --- News (via /api/news) --- */
  async function loadNews(cat: string) {
    setNewsCat(cat); setNewsLoading(true); setNewsErr("");
    try {
      const r = await fetch(`/api/news?cat=${encodeURIComponent(cat)}`);
      if (!r.ok) throw new Error("news failed");
      const j = await r.json();
      setNewsItems(Array.isArray(j.items) ? j.items : []);
    } catch { setNewsErr("News load nahi hui — dobara try karein."); setNewsItems([]); }
    finally { setNewsLoading(false); }
  }

  /* --- Weather (via /api/weather) --- */
  async function loadWeather(c: string) {
    const q = c.trim(); if (!q) return;
    setCity(q); setWxLoading(true); setWxErr("");
    try {
      const r = await fetch(`/api/weather?city=${encodeURIComponent(q)}`);
      if (!r.ok) throw new Error("weather failed");
      const j = await r.json();
      setWx(j);
    } catch { setWxErr("Weather load nahi hua."); setWx(null); }
    finally { setWxLoading(false); }
  }

  function renderMusic() {
    const q = songQ.trim();
    return (
      <div className="ax-panel">
        <h2 className="ax-panel-title"><Music size={18} /> Music</h2>
        <div className="ax-chips" role="tablist" aria-label="Music sections">
          <button className={musicMode === "radio" ? "ax-chip active" : "ax-chip"} onClick={() => { setMusicMode("radio"); if (!stations.length) loadRadio(radioCat); }}>Live Radio</button>
          <button className={musicMode === "songs" ? "ax-chip active" : "ax-chip"} onClick={() => setMusicMode("songs")}>Songs</button>
          {hasNative && <button className={musicMode === "phone" ? "ax-chip active" : "ax-chip"} onClick={() => setMusicMode("phone")}>Phone Songs</button>}
        </div>
        {musicMode === "radio" && (
          <>
            <div className="ax-chips">{RADIO_CATS.map((c) => (<button key={c.id} className={radioCat === c.id ? "ax-chip active" : "ax-chip"} onClick={() => loadRadio(c.id)}>{c.label}</button>))}</div>
            {radioLoading && <p className="ax-muted">Stations load ho rahe hain…</p>}
            {!radioLoading && !stations.length && <p className="ax-muted">Koi station nahi mila.</p>}
            <div className="ax-list-rows">
              {stations.map((s) => {
                const url = s.url_resolved || s.url || "";
                const active = playing?.url === url;
                return (
                  <div key={s.stationuuid} className="ax-row">
                    <button className="ax-play" aria-label={active && isPlaying ? "Pause" : "Play"} onClick={() => url && playUrl(s.name, url)}>{active && isPlaying ? <Pause size={16} /> : <Play size={16} />}</button>
                    <div className="ax-row-text"><b>{s.name}</b><small>{s.country || ""}</small></div>
                  </div>
                );
              })}
            </div>
          </>
        )}
        {musicMode === "songs" && (
          <>
            <div className="ax-wx-search">
              <input value={songQ} onChange={(e) => setSongQ(e.target.value)} placeholder="Song ya singer search karein…" aria-label="Search songs" onKeyDown={(e) => { if (e.key === "Enter") searchSongs(songQ); }} />
              <button onClick={() => searchSongs(songQ)}><Search size={15} /> Search</button>
            </div>
            <div className="ax-ext-apps">
              {MUSIC_APPS.map((a) => (<a key={a.id} className="ax-chip" href={a.url(q || "pakistani songs")} target="_blank" rel="noreferrer">{a.label} ↗</a>))}
            </div>
            {songLoading && <p className="ax-muted">Songs search ho rahi hai…</p>}
            {!songLoading && songs.length > 0 && <p className="ax-muted">Tap a song to play its 30-second preview.</p>}
            <div className="ax-list-rows">
              {songs.map((s) => (
                <div key={s.trackId} className="ax-row">
                  {s.artworkUrl100 && <img src={s.artworkUrl100} alt="" width={40} height={40} />}
                  <button className="ax-play" aria-label="Play preview" disabled={!s.previewUrl} onClick={() => s.previewUrl && playUrl(`${s.trackName} — ${s.artistName}`, s.previewUrl)}><Play size={16} /></button>
                  <div className="ax-row-text"><b>{s.trackName}</b><small>{s.artistName}</small></div>
                </div>
              ))}
            </div>
          </>
        )}
        {musicMode === "phone" && hasNative && (
          <>
            <p className="ax-muted">Phone songs sirf app mein milte hain.</p>
            <button className="ax-chip" onClick={loadPhoneSongs}>{phoneLoading ? "Loading…" : "Load phone songs"}</button>
            <button className="ax-chip" onClick={() => { const nb = (window as any).AirahNative; try { nb?.stopMusic(); } catch { /* ignore */ } }}>Stop music</button>
            <div className="ax-list-rows">
              {phoneSongs.map((s, i) => (
                <div key={s.key || `${s.title}-${i}`} className="ax-row">
                  <button className="ax-play" aria-label="Play" onClick={() => playPhoneSong(i)}><Play size={16} /></button>
                  <div className="ax-row-text"><b>{s.title}</b><small>{[s.artist, s.album].filter(Boolean).join(" · ")}</small></div>
                </div>
              ))}
            </div>
            {!phoneLoading && !phoneSongs.length && <p className="ax-muted">Abhi koi song load nahi hua.</p>}
          </>
        )}
      </div>
    );
  }

  function renderNews() {
    return (
      <div className="ax-panel">
        <h2 className="ax-panel-title"><Newspaper size={18} /> News</h2>
        <div className="ax-chips">{NEWS_CATS.map((c) => (<button key={c.id} className={newsCat === c.id ? "ax-chip active" : "ax-chip"} onClick={() => loadNews(c.id)}>{c.label}</button>))}</div>
        {newsLoading && <p className="ax-muted">News load ho rahi hai…</p>}
        {newsErr && <p className="ax-err">{newsErr}</p>}
        {!newsLoading && !newsErr && !newsItems.length && <p className="ax-muted">Koi news nahi mili.</p>}
        <div className="ax-news-list">
          {newsItems.map((it, i) => {
            const title = it.title_ur || it.title_en || it.title || "";
            const desc = it.summary_ur || it.desc || "";
            return (
              <a key={i} className="ax-news-item" href={it.link} target="_blank" rel="noreferrer">
                <b>{title}</b>
                {desc && <span>{desc}</span>}
                <small>{[it.source, it.time ? String(it.time).slice(0, 16) : ""].filter(Boolean).join(" · ")}</small>
              </a>
            );
          })}
        </div>
      </div>
    );
  }

  function renderWeather() {
    return (
      <div className="ax-panel">
        <h2 className="ax-panel-title"><CloudSun size={18} /> Weather</h2>
        <div className="ax-wx-search">
          <input value={city} onChange={(e) => setCity(e.target.value)} placeholder="City — e.g. Karachi" aria-label="City" onKeyDown={(e) => { if (e.key === "Enter") loadWeather(city); }} />
          <button onClick={() => loadWeather(city)}><Search size={15} /> Check</button>
        </div>
        <div className="ax-chips">{WX_CITIES.map((c) => (<button key={c} className={city === c ? "ax-chip active" : "ax-chip"} onClick={() => loadWeather(c)}>{c}</button>))}</div>
        {wxLoading && <p className="ax-muted">Weather load ho raha hai…</p>}
        {wxErr && <p className="ax-err">{wxErr}</p>}
        {wx && (
          <div className="ax-wx">
            <div className="ax-wx-now">
              <div className="ax-wx-temp">{wx.current.condition?.emoji || ""} {wx.current.temp ?? "—"}°C</div>
              <div>{wx.current.condition?.roman || wx.current.condition?.en || ""}</div>
              <div className="ax-muted">{wx.city}{wx.country ? `, ${wx.country}` : ""} · Feels like {wx.current.feels_like ?? "—"}°C · Humidity {wx.current.humidity ?? "—"}% · Wind {wx.current.wind ?? "—"} km/h</div>
            </div>
            <h3>Next hours</h3>
            <div className="ax-wx-row">
              {wx.hourly.map((h, i) => (<div key={i} className="ax-wx-cell"><span>{(h.time || "").slice(11, 16)}</span><span>{h.condition?.emoji || ""}</span><b>{h.temp ?? "—"}°</b><small>{h.rain_prob != null ? `${h.rain_prob}% rain` : ""}</small></div>))}
            </div>
            <h3>Next 7 days</h3>
            <div className="ax-wx-row">
              {wx.daily.map((d, i) => (<div key={i} className="ax-wx-cell"><span>{(d.date || "").slice(5)}</span><span>{d.condition?.emoji || ""}</span><b>{d.max ?? "—"}° / {d.min ?? "—"}°</b><small>{d.rain_prob != null ? `${d.rain_prob}% rain` : ""}</small></div>))}
            </div>
          </div>
        )}
      </div>
    );
  }

  const rtl = lang === "ur" || lang === "ar";
  return (
    <div className="shell">
      <aside className={`sidebar ${open ? "open" : ""}`}>
        <div className="brand"><div className="brand-mark"><Sparkles size={22} /></div>
          <div><b>Airah AI</b><small>PERSONAL ASSISTANT</small></div></div>
        <button className="new-chat" onClick={() => { setCid(null); setOpen(false); }}><Plus size={17} /> New conversation</button>
        <div className="side-label">RECENT</div>
        <nav className="ax-list" aria-label="Conversations">
          {chats.map((c) => (
            <div key={c.id} className={`ax-item ${c.id === cid ? "active" : ""}`}>
              <button onClick={() => { setCid(c.id); setOpen(false); }}>{c.title}</button>
              <button aria-label={`Delete ${c.title}`} onClick={() => { setChats((cs) => cs.filter((x) => x.id !== c.id)); if (c.id === cid) setCid(null); }}><Trash2 size={14} /></button>
            </div>
          ))}
          {!chats.length && <p className="ax-empty">No conversations yet.</p>}
        </nav>
      </aside>

      <main className="main">
        <header>
          <button className="ax-menu icon-btn" aria-label="Open menu" onClick={() => setOpen((o) => !o)}><Menu size={20} /></button>
          <div><span className="eyebrow">YOUR MULTILINGUAL AI</span><h1>How can I help today?</h1></div>
          <label className="language"><Globe size={16} /><span className="ax-sr">Language</span>
            <select value={lang} onChange={(e) => setLang(e.target.value)}>{LANGS.map((l) => <option key={l.id} value={l.id}>{l.name}</option>)}</select></label>
        </header>

        <nav className="ax-tabs" aria-label="Sections">
          <button className={`ax-tab ${tab === "chat" ? "active" : ""}`} onClick={() => setTab("chat")}><Sparkles size={15} /> Chat</button>
          <button className={`ax-tab ${tab === "music" ? "active" : ""}`} onClick={() => setTab("music")}><Music size={15} /> Music</button>
          <button className={`ax-tab ${tab === "news" ? "active" : ""}`} onClick={() => setTab("news")}><Newspaper size={15} /> News</button>
          <button className={`ax-tab ${tab === "weather" ? "active" : ""}`} onClick={() => setTab("weather")}><CloudSun size={15} /> Weather</button>
          <button className="ax-voice-toggle" onClick={() => setVoiceGender((g) => (g === "female" ? "male" : "female"))} title="AI voice: female or male">Voice: {voiceGender === "female" ? "Female" : "Male"}</button>
        </nav>

        <section className="content">
          {tab === "chat" ? (
            !msgs.length ? (
              <div className="welcome">
                <div className="orb"><div className="orb-core"><Sparkles size={34} /></div></div>
                <h2>Your ideas, amplified.</h2>
                <p>Ask a question, explore an idea, or tell Airah what you need.</p>
                <div className="suggestions">
                  {["Explain a difficult topic simply", "Help me write something", "Translate this into Urdu", "Practice a new language"].map((s) => (
                    <button key={s} onClick={() => send(s)}><Sparkles size={15} />{s}</button>))}
                </div>
              </div>
            ) : (
              <div className="messages" dir={rtl ? "rtl" : "auto"} aria-live="polite">
                {msgs.map((m, i) => (
                  <div key={i} className={`message ${m.role}`}>
                    <div className="avatar" aria-hidden="true">{m.role === "assistant" ? "A" : "You"}</div>
                    <div className="bubble" dir="auto">
                      {m.role === "assistant"
                        ? (m.text ? <ReactMarkdown remarkPlugins={[remarkGfm]}>{m.text}</ReactMarkdown> : <span className="ax-dots" aria-label="Airah is typing">●●●</span>)
                        : m.text}
                      {m.role === "assistant" && m.text && (
                        <div className="ax-actions">
                          <button aria-label="Read aloud" onClick={() => speak(m.text)}><Volume2 size={15} /></button>
                          <button aria-label="Copy" onClick={() => { navigator.clipboard?.writeText(m.text); setNote("Copied"); }}><Copy size={15} /></button>
                          {m.error && <button onClick={regenerate}>Try again</button>}
                          {i === msgs.length - 1 && !m.error && !busy && <button aria-label="Regenerate" onClick={regenerate}><RefreshCw size={15} /></button>}
                        </div>)}
                    </div>
                  </div>))}
                <div ref={end} />
              </div>
            )
          ) : tab === "music" ? renderMusic() : tab === "news" ? renderNews() : renderWeather()}
        </section>

        {/* Persistent mini player — stays mounted across tabs so music keeps playing while chatting. */}
        <div className="ax-miniplayer" style={{ display: playing ? "flex" : "none" }}>
          <Music size={15} /><span className="ax-now-name">{playing?.name}</span>
          <audio ref={audioRef} controls preload="none" onPlay={() => setIsPlaying(true)} onPause={() => setIsPlaying(false)} onEnded={() => setIsPlaying(false)} />
          <button className="ax-stop" onClick={stopPlayback}><Square size={14} /> Stop</button>
        </div>

        <footer>
          {note && <div className="ax-toast" role="status">{note}</div>}
          {tab === "chat" && (
            <>
              <div className="composer">
                <textarea aria-label="Message Airah" value={text} rows={1} placeholder="Message Airah..."
                  onChange={(e) => setText(e.target.value)} maxLength={4000}
                  onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } }} />
                <button className={`icon-btn ${listening ? "ax-rec" : ""}`} aria-label={listening ? "Listening…" : "Voice input"} onClick={mic}><Mic size={19} /></button>
                {busy
                  ? <button className="send" aria-label="Stop" onClick={() => ctl.current?.abort()}><Square size={16} /></button>
                  : <button className="send" aria-label="Send" disabled={!text.trim()} onClick={() => send()}><Send size={18} /></button>}
              </div>
              <small>Airah can make mistakes. Verify important information.</small>
            </>
          )}
          <nav className="legal-links" aria-label="Legal and support">
            <a href="/privacy-policy.html">Privacy Policy</a>
            <span aria-hidden="true">·</span>
            <a href="/terms.html">Terms of Service</a>
            <span aria-hidden="true">·</span>
            <a href="mailto:silkylineai@gmail.com">Contact</a>
          </nav>
        </footer>
      </main>
    </div>
  );
}
