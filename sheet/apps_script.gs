/**
 * Job Queue sheet — web app that build_feed.py (GitHub Actions) writes new jobs into.
 *
 * Setup: paste this into Extensions → Apps Script of the "Job Queue" sheet, add a
 * Script Property FEED_SECRET (Project Settings → Script properties), then
 * Deploy → New deployment → Web app (Execute as: Me, Who has access: Anyone).
 * The secret is what protects it; the /exec URL alone can't read or write.
 *
 * After editing this code: Deploy → Manage deployments → edit → Version: New version.
 */

var SHEET_NAME = 'Jobs';
var HEADERS = ['Status', 'Apply link', 'Job title', 'Company', 'Use resume', 'Match', 'Apply type',
               'H1B', 'Location', 'Posted', 'Added (ET)', 'Notes', 'Job ID'];
var STATUSES = ['Applied', 'Skipped', 'Failed'];

function doPost(e) {
  var req;
  try {
    req = JSON.parse(e.postData.contents);
  } catch (err) {
    return reply_({ok: false, error: 'bad json'});
  }
  var secret = PropertiesService.getScriptProperties().getProperty('FEED_SECRET');
  if (!secret || req.secret !== secret) {
    return reply_({ok: false, error: 'unauthorized'});
  }
  var sheet = getSheet_();
  if (req.action === 'state') {
    return reply_({ok: true, headers: HEADERS, rows: readRows_(sheet)});
  }
  if (req.action === 'append') {
    var rows = req.rows || [];
    var lock = LockService.getScriptLock();
    lock.waitLock(30000);
    try {
      if (rows.length) {
        var clean = rows.map(function (r) {
          var out = [];
          for (var i = 0; i < HEADERS.length; i++) out.push(r[i] === undefined || r[i] === null ? '' : String(r[i]));
          return out;
        });
        sheet.getRange(sheet.getLastRow() + 1, 1, clean.length, HEADERS.length).setValues(clean);
      }
    } finally {
      lock.releaseLock();
    }
    return reply_({ok: true, appended: rows.length, total: Math.max(0, sheet.getLastRow() - 1)});
  }
  return reply_({ok: false, error: 'unknown action'});
}

function getSheet_() {
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var sheet = ss.getSheetByName(SHEET_NAME);
  if (!sheet) {
    sheet = ss.insertSheet(SHEET_NAME);
  }
  if (sheet.getLastRow() === 0) {
    sheet.getRange(1, 1, 1, HEADERS.length).setValues([HEADERS]).setFontWeight('bold');
    sheet.setFrozenRows(1);
    // Plain text everywhere, so dates/IDs stay exactly as written (no auto-conversion).
    sheet.getRange(1, 1, sheet.getMaxRows(), HEADERS.length).setNumberFormat('@');
    var rule = SpreadsheetApp.newDataValidation().requireValueInList(STATUSES, true)
        .setAllowInvalid(true).build();
    sheet.getRange(2, 1, sheet.getMaxRows() - 1, 1).setDataValidation(rule);
    sheet.setColumnWidth(2, 320);
    sheet.setColumnWidth(3, 280);
  }
  return sheet;
}

function readRows_(sheet) {
  var last = sheet.getLastRow();
  if (last < 2) return [];
  var values = sheet.getRange(2, 1, last - 1, HEADERS.length).getDisplayValues();
  return values.map(function (v) {
    return {status: v[0], apply_url: v[1], title: v[2], company: v[3], use_resume: v[4],
            match: v[5], apply_ease: v[6], h1b: v[7], location: v[8], posted: v[9],
            added: v[10], notes: v[11], id: v[12]};
  });
}

function reply_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
