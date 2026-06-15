import os
import json
import httpx
import asyncio
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

# ===== CONFIG =====
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_BOT_TOKEN")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "YOUR_GROQ_KEY")
AUTHORIZED_USER = os.environ.get("AUTHORIZED_USER", "")  # اختياري - رقم ID المستخدم

# ===== STATE =====
sessions = {}  # user_id -> {rounds, q19, active}

# ===== CLASSIFY =====
def cls(v):
    if v >= 10: return {"type": "💥 استثنائية", "dir": "ex"}
    if v >= 4:  return {"type": "📈 UP قوية",   "dir": "up"}
    if v >= 2:  return {"type": "📈 UP",         "dir": "up"}
    if v >= 1.8:return {"type": "📈 رمادية",    "dir": "up"}
    return              {"type": "📉 DOWN",       "dir": "dn"}

# ===== BUILD PROMPT =====
def build_prompt(rounds, q19):
    n = len(rounds)
    if n == 0: return ""
    
    up  = sum(1 for r in rounds if cls(r)["dir"] == "up")
    ex  = sum(1 for r in rounds if cls(r)["dir"] == "ex")
    dn  = n - up - ex
    
    # المتتاليات
    ds = us = 0
    for r in reversed(rounds):
        d = cls(r)["dir"]
        if d in ("dn", "ex"):
            if us > 0: break
            ds += 1
        else:
            if ds > 0: break
            us += 1
    
    dp = round(dn/n*100)
    up_pct = round(up/n*100)
    ex_pct = round(ex/n*100)
    ctx = "DOWN مهيمنة" if dn/n > 0.55 else "UP مهيمنة" if up/n > 0.55 else "كثيفة استثنائيات" if ex/n > 0.12 else "متوازنة"
    last5 = ", ".join(str(r) for r in rounds[-5:])
    vals  = ", ".join(str(r) for r in rounds)
    
    return f"""أنت محلل استراتيجية Crash. طبّق هذه القواعد بدقة:

Q1: 3-4 متشابهة ∴ عكسها
Q2: {ds}j DOWN متتالية – عتبة متكيّفة مع الكثافة
Q2+: 4-5 DOWN < 1.80 ∴ UP قوية | Q2++: 5+ DOWN < 1.50 ∴ UP مؤكدة
Q3: > 10x ∴ DOWN داعمة (أضعف في UP مهيمنة)
Q4: > 4.00 ∴ DOWN داعمة
Q6: 3+ UP > 2.50 ∴ DOWN (أضعف في UP مهيمنة)
Q7: DOWN واحدة في جلسة DOWN ∴ خفض 15%
Q8: دورية استثنائيات ∴ توقع القادمة
Q9: 1.80-2.20 رمادية ∴ تُضعف الإشارة
Q11: DOWN أو UP > 70% ∴ عكس الجمهور
Q13: ذعر/جشع/انتقام/ثقة/اتباع ∴ عكس
Q19: نجاح +5% | فشل -10% (الحالي: {'+' if q19>=0 else ''}{q19}%)
Q20: اضبط الأوزان كل 5j
Q21: تكرار Q ∴ وزنها ×0.5→×1.5
Q22: فرق < 10% ∴ لا إشارة
Q25: UP مهيمنة + 2 UP متتاليتان ∴ داعم UP

السياق: {ctx} | UP {up_pct}% | DOWN {dp}% | استث. {ex_pct}%
المتتالية الحالية: {ds}j DOWN أو {us}j UP
آخر 5: {last5}
كل البيانات: {vals}

أعطِ الإشارة فقط في JSON بدون أي نص:
{{"signal":"🟢UP أو 🔴DOWN أو ⚫لا إشارة","up_pct":رقم,"dn_pct":رقم,"confidence":"قوية أو معتدلة أو ضعيفة","active_rules":["Q2×{ds}","..."],"explanation":"جملة واحدة بالعربية","q19_change":رقم}}"""

# ===== GROQ ANALYSIS =====
async def analyze(rounds, q19):
    prompt = build_prompt(rounds, q19)
    if not prompt:
        return None
    
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {GROQ_API_KEY}"
            },
            json={
                "model": "llama-3.3-70b-versatile",
                "max_tokens": 300,
                "temperature": 0.1,
                "messages": [
                    {"role": "system", "content": "أنت محلل Crash. أجب دائماً بـ JSON فقط."},
                    {"role": "user", "content": prompt}
                ]
            }
        )
        data = resp.json()
        text = data["choices"][0]["message"]["content"]
        text = text.replace("```json", "").replace("```", "").strip()
        
        import re
        m = re.search(r'\{[\s\S]*\}', text)
        if m:
            return json.loads(m.group(0))
    return None

# ===== FORMAT RESPONSE =====
def format_signal(result, j_num, val):
    if not result:
        return f"⚠️ خطأ في التحليل"
    
    sig = result.get("signal", "⚫")
    up  = result.get("up_pct", 50)
    dn  = result.get("dn_pct", 50)
    conf = result.get("confidence", "--")
    rules = result.get("active_rules", [])
    expl = result.get("explanation", "")
    diff = abs(up - dn)
    
    rules_str = " | ".join(rules[:4]) if rules else "--"
    
    msg = f"*j{j_num}* ← `{val}x` {cls(val)['type']}\n\n"
    msg += f"*{sig}* {max(up,dn)}% – {conf}\n"
    msg += f"فرق {diff}%{'  ✅' if diff >= 25 else ''}\n\n"
    msg += f"📌 {rules_str}\n"
    if expl:
        msg += f"💬 _{expl}_"
    
    return msg

# ===== COMMANDS =====
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    sessions[uid] = {"rounds": [], "q19": 0, "active": False}
    await update.message.reply_text(
        "⚡ *Crash v6.0 AI Bot*\n\n"
        "الأوامر:\n"
        "/new ← جلسة جديدة\n"
        "/end ← إنهاء الجلسة\n"
        "/stats ← إحصائيات\n\n"
        "أرسل رقم الجولة مباشرة مثلاً: `1.54`",
        parse_mode="Markdown"
    )

async def new_session(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    sessions[uid] = {"rounds": [], "q19": 0, "active": True}
    await update.message.reply_text("▶ *جلسة جديدة بدأت!*\nأرسل قيمة الجولة الأولى:", parse_mode="Markdown")

async def end_session(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in sessions or not sessions[uid]["rounds"]:
        await update.message.reply_text("لا توجد جلسة نشطة")
        return
    
    s = sessions[uid]
    n = len(s["rounds"])
    up = sum(1 for r in s["rounds"] if cls(r)["dir"] == "up")
    ex = sum(1 for r in s["rounds"] if cls(r)["dir"] == "ex")
    dn = n - up - ex
    
    msg = f"⏹ *تقرير الجلسة*\n\n"
    msg += f"جولات: {n}\n"
    msg += f"🟢 UP: {up} ({round(up/n*100)}%)\n"
    msg += f"🔴 DOWN: {dn} ({round(dn/n*100)}%)\n"
    msg += f"💥 استثنائيات: {ex}\n"
    msg += f"Q19: {'+' if s['q19']>=0 else ''}{s['q19']}%"
    
    sessions[uid] = {"rounds": [], "q19": 0, "active": False}
    await update.message.reply_text(msg, parse_mode="Markdown")

async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in sessions or not sessions[uid]["rounds"]:
        await update.message.reply_text("لا توجد بيانات")
        return
    
    s = sessions[uid]
    n = len(s["rounds"])
    up = sum(1 for r in s["rounds"] if cls(r)["dir"] == "up")
    ex = sum(1 for r in s["rounds"] if cls(r)["dir"] == "ex")
    dn = n - up - ex
    
    msg = f"📊 *إحصائيات الجلسة*\n"
    msg += f"j{n} | UP:{up} DOWN:{dn} استث.:{ex}\n"
    msg += f"Q19: {'+' if s['q19']>=0 else ''}{s['q19']}%\n"
    msg += f"آخر 5: {', '.join(str(r) for r in s['rounds'][-5:])}"
    
    await update.message.reply_text(msg, parse_mode="Markdown")

# ===== HANDLE ROUND =====
async def handle_round(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = update.message.text.strip().replace(",", ".")
    
    try:
        val = float(text)
        if val < 1:
            raise ValueError
    except:
        await update.message.reply_text("❌ أرسل رقم صحيح مثلاً: 1.54")
        return
    
    # إنشاء جلسة تلقائياً إذا لم توجد
    if uid not in sessions:
        sessions[uid] = {"rounds": [], "q19": 0, "active": True}
    
    sessions[uid]["active"] = True
    sessions[uid]["rounds"].append(val)
    s = sessions[uid]
    j = len(s["rounds"])
    
    # رسالة انتظار
    wait_msg = await update.message.reply_text("⏳ Groq يحلل...")
    
    try:
        result = await analyze(s["rounds"], s["q19"])
        
        # تحديث Q19
        if result and result.get("q19_change"):
            s["q19"] = max(-30, min(50, s["q19"] + result["q19_change"]))
        
        response = format_signal(result, j, val)
        await wait_msg.edit_text(response, parse_mode="Markdown")
        
    except Exception as e:
        await wait_msg.edit_text(f"⚠️ خطأ: {str(e)[:50]}\nاستمر في إدخال الأرقام")

# ===== MAIN =====
def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("new", new_session))
    app.add_handler(CommandHandler("end", end_session))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_round))
    
    print("✅ Bot started!")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
