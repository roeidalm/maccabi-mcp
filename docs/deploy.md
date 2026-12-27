# התקנה על שרת פרטי

שרת ה־MCP והדפדפן פועלים באותה מכונת Linux. לקוח MCP מקומי מפעיל את השרת דרך stdio. הגישה לחשבון עוברת דרך שירות systemd ושני שקעי Unix מקומיים. אין צורך במחשב נוסף או בפתיחת פורט רשת.

## התקנה

נדרשים Ubuntu עם Python 3.11 ומעלה, מודול venv, ‏[uv](https://docs.astral.sh/uv/) ו־Google Chrome. הריצו מתוך עותק בדוק של המאגר על השרת. ההתקנה מיועדת למכונה פרטית ולבעל חשבון יחיד. למנהל המכונה יש גישה לנתוני השירות.

```sh
uv export --locked --no-dev --no-emit-project > requirements.txt
sudo sh deploy/install.sh
sudo systemctl is-active maccabi-mcp
sudo /usr/local/bin/maccabi-mcp status
```

סקרו את `deploy/install.sh` לפני הרצה. הוא יוצר שלושה חשבונות שירות ללא shell, מתקין את קוד המקור והתלויות תחת `/opt/maccabi-mcp` ומפעיל את היחידה `maccabi-mcp.service`. התקנה חוזרת מחליפה את קובצי השירות ומסיימת את חיבור הדפדפן הקיים.

מנהל השרת יכול להגדיר ברירות מחדל מקומיות ב־`/etc/default/maccabi-mcp`. השתמשו בקובץ בבעלות מנהל המערכת ובשורות פשוטות בתבנית `KEY=value`, בלי מירכאות או הרחבת משתנים. הקובץ משותף לחשבונות השירות ואינו מיועד לסודות. לאחר שינוי הפעילו מחדש את השירות ואת לקוח ה־MCP.

## ארכיון מוצפן אופציונלי

כדי לקרוא את [הנחיות ההפניות](skill.md) התקינו גם את `poppler-utils` בשירות הארכיון באמצעות `sudo apt-get install --no-install-recommends poppler-utils`. לקוחות מרוחקים אינם צריכים להתקין אותו.

להפעלה חד־פעמית קראו את [הוראות הסנכרון והאחסון](archive.md). השימוש ב־`sudo /usr/local/sbin/maccabi-configure-archive` מפעיל מחדש את השירות ומעניק ללקוחות פרטיים גישה לרשומות מסונכרנות גם לאחר התנתקות ממכבי. אשף ההפעלה נפרד מהתקנת הקוד. אפשר להפעיל את הארכיון גם בלי 1Password.

## חיבור סוכן

| מצב | חשבון מערכת | פקודה |
| --- | --- | --- |
| חיפוש ציבורי בלבד | `maccabi-public` | `/usr/local/bin/maccabi-mcp public` |
| שימוש פרטי | `maccabi-reader` | `/usr/local/bin/maccabi-mcp serve` |
| כניסה ואישור פעולות | `maccabi-mcp` | במסוף אישי בלבד |

הדוגמה מתאימה ללקוח פרטי שרץ בחשבון `maccabi-reader`. אם הלקוח רץ בחשבון אחר, אפשר להגדיר במנהל המערכת הרשאה להפעלת הפקודה הספציפית בחשבון המתאים. אין לתת לסוכן הרשאות מנהל או גישה לפקודות האישור. הימנעו מחיבור הכלים האישיים לצ׳אט משותף או לשער שמקבל הודעות מגורמים לא מהימנים.

```json
{
  "mcpServers": {
    "maccabi": {
      "command": "/usr/local/bin/maccabi-mcp",
      "args": ["serve"]
    }
  }
}
```

## כניסה ואישור אישי

כדי להזין את המזהה ישירות מהשרת, אפשר להגדיר [חשבון שירות וכספת 1Password](vault.md). הגדרה זו אופציונלית. האסימון נשמר בנפרד מקובץ ברירות המחדל המשותף.

בעל החשבון יכול להשתמש במסוף פרטי על השרת. ההפעלה באמצעות `sudo` מורידה הרשאות לחשבון המתאים לפני פתיחת הדפדפן.

```sh
sudo /usr/local/bin/maccabi-mcp login --method push
sudo /usr/local/bin/maccabi-mcp status
```

אשרו בטלפון ובדקו את הפרופיל במסוף. אפשר להשתמש גם ב־`--method sms`. המצב `login_required` מציין שהשירות זמין ונדרשת כניסה. המצב `service_unavailable` מציין שצריך לבדוק את השירות והרשאות הגישה המקומיות.

לאחר הכנת פעולה בידי הסוכן, הריצו בעצמכם `sudo /usr/local/bin/maccabi-mcp review`. בסיום הריצו `sudo /usr/local/bin/maccabi-mcp logout`. לכיבוי השירות הריצו `sudo systemctl disable --now maccabi-mcp`.
