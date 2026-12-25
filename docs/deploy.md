# התקנה פרטית בענן

שרת ה־MCP רץ לפי דרישה על מחשב Linux, דרך stdio. לא נפתח פורט HTTP. החיבור ללקוח עובר ב־SSH. השתמשו במכונה פרטית ובחשבון נפרד לכל אדם. מי שמחזיק בהרשאות מנהל על המכונה יכול לקרוא את הנתונים החשופים לה.

## התקנת הקוד

הדוגמה מיועדת ל־Ubuntu עם Python 3.11 ומעלה, מודול venv, Google Chrome ו־OpenSSH. הכינוי `my-private-host` מייצג יעד SSH מנוהל עם הרשאת מנהל להתקנה. ודאו את זהות המארח ואת הרשאותיו מראש. להתקנה במחשב האישי בלבד ראו את ה־README.

סקרו את `deploy/install.sh` לפני הרצה. הוא מיועד להתקנה ייעודית, יוצר שלושה חשבונות מערכת ללא shell, מתקין את קוד המקור והתלויות הנעולות תחת `/opt/maccabi-mcp`, יוצר פקודה ב־`/usr/local/bin` ומפעיל יחידת systemd. התקנה חוזרת מחליפה את קובצי השירות ומסיימת את החיבור הקיים.

```sh
uv export --locked --no-dev --no-emit-project > requirements.txt
tar -cf - requirements.txt deploy/install.sh deploy/maccabi-mcp deploy/maccabi-mcp.service deploy/desktop-access src/maccabi_mcp/*.py |
  ssh my-private-host 'set -eu
    install -d -m 700 /opt/maccabi-mcp/staging
    cd /opt/maccabi-mcp/staging
    tar xf -
    sh deploy/install.sh'
```

העניקו לסוכן פרטי רק פקודה קבועה להרצת השרת. לדוגמה, מנהל המחשב יכול להגדיר מפתח SSH ייעודי עם `restrict,command="/usr/local/bin/maccabi-mcp serve"` בקובץ המפתחות המורשים. שמרו את המפתח שמאפשר כניסת מנהל מחוץ להישג ידו של הסוכן. לחיפוש ציבורי החליפו את `serve` ב־`public`. אין להעניק לסוכן גישה חופשית למסוף בעל החשבון.

```json
{
  "mcpServers": {
    "maccabi": {
      "command": "ssh",
      "args": ["-T", "-o", "BatchMode=yes", "my-private-agent", "/usr/local/bin/maccabi-mcp", "serve"]
    }
  }
}
```

הכינוי `my-private-agent` צריך להשתמש במפתח המוגבל. בהפעלת לקוח ישירות במכונה אפשר להגדיר פקודה מקומית עם אותן מגבלות. אין לחבר את השרת הפרטי לקבוצות, לצ׳אט משותף או לשער שמקבל הודעות ממקורות לא מהימנים.

## דפדפן במחשב האישי

מצב זה שימושי כאשר רוצים שהכניסה תתבצע במחשב האישי. בהתקנה שנבדקה, האתר החזיר HTTP 403 למכונת הענן. אם האתר דוחה גישה, אל תנסו להסוות בקשות או לעקוף את בדיקת האתר. השתמשו בממשק הרגיל ממחשב שבו יש לכם גישה.

```sh
ssh my-private-host 'touch /etc/maccabi-mcp.desktop'
./deploy/connect my-private-host
```

השאירו את הפקודה פתוחה במחשב האישי. היא מפעילה בו את השירות ומחברת שני שקעי Unix באמצעות SSH. אחד מיועד למדריך הציבורי והשני לכלים האישיים. אין גישה מרחוק לשקע האישור, לקוד הכניסה או לשליטה כללית בדפדפן. תוצאות של כלים אישיים כן עוברות לשרת ולסוכן. ההעברה מחייבת תמיכה בהעברת שקעי Unix בשרת SSH.

בחלון נוסף במחשב האישי הריצו `.venv/bin/maccabi-mcp login --method browser` והשלימו את האימות ואישור הפרופיל. גם `review` ו־`logout` פועלים במחשב האישי. הקלדה של Ctrl-C בחלון החיבור תסגור את הקישור. אחרי ניתוק ייתכן שיידרשו כמה שניות לפינוי השקעים. להפעלה חוזרת השתמשו שוב ב־`./deploy/connect`.

## דפדפן בענן

כאשר אפשר להיכנס למכבי ישירות מהמכונה והדגל `/etc/maccabi-mcp.desktop` אינו קיים, השירות יוכל להשתמש ב־Chrome שעליה. בעל החשבון מפעיל את הפקודות במסוף פרטי משלו.

```sh
ssh -t my-private-host /usr/local/bin/maccabi-mcp login --method push
ssh -t my-private-host /usr/local/bin/maccabi-mcp review
ssh my-private-host /usr/local/bin/maccabi-mcp logout
```

במצב ענן מלא ניתן להעביר את שדה שם המשתמש מ־1Password ישירות דרך SSH, בלי קובץ ביניים. אל תפעילו רישום של הקלט או מצב ניפוי שגיאות. השלימו אישור פרופיל במסוף נפרד תוך שתי דקות.

```sh
op item get "Maccabi" --fields username | ssh -T my-private-host /usr/local/bin/maccabi-mcp login --method push --stdin-id
ssh -t my-private-host /usr/local/bin/maccabi-mcp authorize
```

בדקו `ssh my-private-host /usr/local/bin/maccabi-mcp status`. המצב `login_required` מציין שהשירות זמין ונדרשת כניסה, ואילו `service_unavailable` מציין שהדפדפן או החיבור הפרטי אינם זמינים. אפשר לבדוק את השירות עם `systemctl is-active maccabi-mcp` ולכבות אותו עם `systemctl disable --now maccabi-mcp`. במצב דפדפן אישי יש לסגור גם את חלון החיבור.
