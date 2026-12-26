"""Save the verified dashboard's latest lab PDF via the owner service only."""

from __future__ import annotations

import asyncio
import base64
from time import monotonic

from . import archive, documents, online, records
from . import portal as site

_SAVE = (
    'button[class*="SavePrint__savePrintBtn"]'
    '[aria-label="שמירה - קובץ PDF נפתח בכרטיסייה חדשה"]:visible'
)

# The browser refuses file downloads. Use only the URL from the observed download
# event, then retrieve the report in the same authenticated tab without redirects.
# Limit bytes after decompression, including responses without a Content-Length.
_FETCH_PDF = r"""async ({url, limit}) => {
  if (new URL(url).origin !== location.origin) return null;
  const response = await fetch(url, {
    mode: 'same-origin', credentials: 'same-origin', redirect: 'error',
    cache: 'no-store', signal: AbortSignal.timeout(30000)
  });
  if (!response.body) return null;
  const reader = response.body.getReader();
  const type = response.headers.get('content-type')?.split(';')[0].trim().toLowerCase();
  const declared = response.headers.get('content-length');
  if (response.status !== 200 || response.redirected || type !== 'application/pdf' ||
      (declared !== null && (!/^\d+$/.test(declared) || Number(declared) > limit))) {
    await reader.cancel();
    return null;
  }
  const bytes = new Uint8Array(limit);
  let size = 0;
  while (true) {
    const {value, done} = await reader.read();
    if (done) break;
    if (size + value.byteLength > limit) {
      await reader.cancel();
      return null;
    }
    bytes.set(value, size);
    size += value.byteLength;
  }
  if (!size) return null;
  return new Promise(resolve => {
    const file = new FileReader();
    file.onload = () => resolve(file.result.split(',')[1]);
    file.onerror = file.onabort = () => resolve(null);
    file.readAsDataURL(new Blob([bytes.subarray(0, size)], {type: 'application/pdf'}));
  });
}"""


async def _verified(session, page, account, profile) -> bool:
    return bool(
        session.active
        and page
        and profile
        and account
        and site.on_host(page, site.PORTAL)
        and await session.verify()
        and await online.verified_member(page, account) == profile
        and session.active
        and session.dashboard
        and session.page is page
        and session.account == account
        and session.profile == profile
        and site.on_host(page, site.PORTAL)
        and monotonic() < session.deadline
    )


async def save_lab_report(session) -> dict:
    """Archive only the current owner's latest report under the service write lock."""
    try:
        if not archive.configured():
            return {"status": "archive_disabled"}
        if not session.dashboard:
            return {"status": "unsupported_layout"}
        page, profile = session.page, session.profile
        account = dict(session.account or {})
        async with asyncio.timeout(75):
            if not await _verified(session, page, account, profile):
                return {"status": "profile_unverified"}
            button = page.locator(_SAVE).filter(has_text=online._exact("שמירה"))
            if await button.count() != 1 or not await button.evaluate("""el =>
                el.checkVisibility({visibilityProperty:true, opacityProperty:true}) &&
                !el.closest('[hidden],[aria-busy=true]')"""):
                return {"status": "unsupported_layout"}
            async with page.expect_download(timeout=30000) as event:
                await online._click(page, button)
            url = (await event.value).url
            if not url.startswith(f"https://{site.PORTAL}/"):
                return {"status": "read_failed"}
            if not await _verified(session, page, account, profile):
                return {"status": "profile_unverified"}
            limit = documents.MAX_PDF_BYTES
            encoded = await page.evaluate(_FETCH_PDF, {"url": url, "limit": limit})
            if not isinstance(encoded, str) or not 0 < len(encoded) <= 4 * ((limit + 2) // 3):
                return {"status": "read_failed"}
            blob = base64.b64decode(encoded, validate=True)
            if not 0 < len(blob) <= limit:
                return {"status": "read_failed"}
            if not await _verified(session, page, account, profile):
                return {"status": "profile_unverified"}
        return documents.index_pdf(session.account, session.profile, blob, "labs")
    except records.OwnerMismatch:
        return {"status": "archive_owner_mismatch"}
    except archive.ArchiveError:
        return {"status": "archive_unavailable"}
    except Exception:  # noqa: BLE001 - browser errors can contain document URLs and data.
        return {"status": "read_failed"}
