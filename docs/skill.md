# שימוש ב־Skill למכבי

ה־[Skill](../skills/maccabi/SKILL.md) מנחה את הסוכן. שרת ה־MCP מספק את הכלים ואוכף את ההפרדה בין קריאה, הכנה ואישור אישי. שינוי בפרטי הכניסה למכבי אינו דורש שינוי ב־Skill.

## בחירת מקור המידע

| בקשה | פעולת הסוכן | כניסה למכבי |
| --- | --- | --- |
| חיפוש רופא במדריך הציבורי | חיפוש לפי תחום, שם מקצועי או עיר | אין צורך |
| מידע ששמור בארכיון | קריאה עם `source="archive"` וציון מועד העדכון ומגבלותיו | אין צורך |
| הכנה למעבדה או בחירת סניף | הצלבת שורות ההפניות עם כל עמודי `review_referrals` ובדיקת ההנחיות בכל טופס רלוונטי | אין צורך עבור מסמכים שמורים |
| מידע אישי עדכני או זמינות אישית | בדיקה אחת של `session_status` ושימוש בחיבור קיים | נדרש חיבור מאושר |
| רענון ארכיון לבקשת המשתמש | `sync_records` למדורים שנבחרו ובדיקת תוצאות הסנכרון | נדרש חיבור מאושר |
| הזמנה, ביטול או הודעה | הכנה בלבד ולאחר מכן אישור נפרד של בעל החשבון | נדרש חיבור מאושר |

במצב `login_required` בעל החשבון נכנס במסוף הפרטי. אם כבר התחיל תהליך כניסה, ממתינים לסיומו. תקלה בשירות או כלי חסר מחייבים בדיקת התקנה. אין להזין קוד חד־פעמי בשיחה.

## התקנה בפרופיל פרטי

הדוגמאות מיועדות לחשבון יחיד שיש לו הרשאה להפעיל את [השרת הפרטי](deploy.md) באמצעות `/usr/local/bin/maccabi-mcp serve`. יש להריץ אותן משורש עותק בדוק של המאגר, בסביבת הלקוח שנבחרה. יש להשתמש בפרופיל פרטי עם מודל מוגדר, ללא ערוצים משותפים. שמרו את התצורה, ההרשאות, היסטוריית השיחה ומסמכי המקור מחוץ למאגר. בחירת פרופיל לבדה אינה מפרידה בין משתמשים בעלי גישה לאותו חשבון מערכת.

הפעילו את [הארכיון המוצפן](archive.md) והתקינו את `pdftotext` במחשב שמריץ את שירות הארכיון. החבילה היא `poppler-utils` ב־Ubuntu ו־`poppler` ב־Homebrew. סנכרון רשומות אינו מוריד קבצים מצורפים. להוספת הפניות חדשות, בעל החשבון מפעיל במסוף הפרטי בזמן חיבור מאושר את `maccabi-mcp sync-attachments --section referrals`.

### OpenClaw

לפרופיל ייעודי בשם `maccabi` עם תיקיית מצב ברירת מחדל, השתמשו ב[פקודות MCP של OpenClaw](https://docs.openclaw.ai/cli/mcp) וב[תיקיית ה־Skills של הפרופיל](https://docs.openclaw.ai/tools/skills).

```sh
install -d -m 700 "$HOME/.openclaw-maccabi/skills/maccabi"
install -m 600 skills/maccabi/SKILL.md "$HOME/.openclaw-maccabi/skills/maccabi/SKILL.md"
openclaw --profile maccabi mcp add maccabi --command /usr/local/bin/maccabi-mcp --arg serve
openclaw --profile maccabi skills info maccabi
openclaw --profile maccabi mcp doctor maccabi --probe
```

### Hermes

בחרו [פרופיל ייעודי](https://hermesagent.com/docs/user-guide/profiles) קיים בשם `maccabi`. אפשר ליצור פרופיל חדש באמצעות `hermes profile create maccabi --no-alias --no-credentials`. בדקו את רשימת הכלים לפני אישור החיבור.

```sh
install -d -m 700 "$HOME/.hermes/profiles/maccabi/skills/maccabi"
install -m 600 skills/maccabi/SKILL.md "$HOME/.hermes/profiles/maccabi/skills/maccabi/SKILL.md"
hermes -p maccabi mcp add maccabi --command /usr/local/bin/maccabi-mcp --args serve
hermes -p maccabi skills list
hermes -p maccabi mcp test maccabi
```

### Codex

```sh
install -d -m 700 "$HOME/.codex/skills/maccabi/agents"
install -m 600 skills/maccabi/SKILL.md "$HOME/.codex/skills/maccabi/SKILL.md"
install -m 600 skills/maccabi/agents/openai.yaml "$HOME/.codex/skills/maccabi/agents/openai.yaml"
```

הגדירו את [חיבור ה־MCP](https://developers.openai.com/codex/mcp/) בקובץ פרטי מחוץ למאגר. בגרסאות Codex CLI התומכות בפרופילים בקבצים נפרדים אפשר להוסיף ל־`~/.codex/maccabi.config.toml` את ההגדרה הבאה.

```toml
[mcp_servers.maccabi]
command = "/usr/local/bin/maccabi-mcp"
args = ["serve"]
tool_timeout_sec = 180
```

בדקו באמצעות `codex -p maccabi mcp get maccabi` ופתחו שיחה חדשה עם `codex -p maccabi`.

## בדיקה אחרי ההתקנה

- בשיחה פרטית בקשו לבדוק מתי עודכנו ההפניות השמורות. ודאו שהתקבל מועד העדכון או הסבר על חוסר במידע, בלי בקשת התחברות.
- בקשו סיכום הכנה לפי כל ההפניות השמורות. בדקו את התשובה מול המסמך המקורי, כולל הערות בסוף הטופס, הוראות איסוף ומסירה, תנאים מיוחדים וסתירות בין טפסים. מסמך חסר או קריאה חלקית דורשים אימות.
- כשהחשבון מנותק, בקשו בדיקת זמינות אישית. הסוכן אמור לעצור אחרי בדיקת מצב החיבור ולהפנות לכניסה פרטית. בחירת סניף, ניווט וביקורות עשויים לדרוש כלי חיפוש נוספים.
