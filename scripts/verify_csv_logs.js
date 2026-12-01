'use strict';

/**
 * Verifies that every data cell in logs/accepted_intakes.csv and
 * logs/rejected_intakes.csv is safe against spreadsheet formula injection
 * (no unguarded leading =, +, -, @, tab, or carriage return) and confirms
 * the expected guarded test entries are present on disk.
 */

const fs = require('fs');
const path = require('path');

const LOG_DIR = path.join(__dirname, '..', 'logs');
const FORMULA_TRIGGER = /^[=+\-@\t\r]|^\s+[=+\-@]/;

function parseCsv(text) {
  const rows = [];
  let row = [];
  let field = '';
  let inQuotes = false;

  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (inQuotes) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          field += '"';
          i += 1;
        } else {
          inQuotes = false;
        }
      } else {
        field += ch;
      }
    } else if (ch === '"') {
      inQuotes = true;
    } else if (ch === ',') {
      row.push(field);
      field = '';
    } else if (ch === '\r') {
      if (text[i + 1] === '\n') i += 1;
      row.push(field);
      rows.push(row);
      row = [];
      field = '';
    } else if (ch === '\n') {
      row.push(field);
      rows.push(row);
      row = [];
      field = '';
    } else {
      field += ch;
    }
  }
  if (field.length > 0 || row.length > 0) {
    row.push(field);
    rows.push(row);
  }
  return rows;
}

function checkFile(filename, expectedGuardedSnippets) {
  const fullPath = path.join(LOG_DIR, filename);
  if (!fs.existsSync(fullPath)) {
    throw new Error(`Expected CSV log not found: ${fullPath}`);
  }
  const rows = parseCsv(fs.readFileSync(fullPath, 'utf8'));
  if (rows.length < 2) {
    throw new Error(`${filename} has no data rows.`);
  }
  const header = rows[0];
  const violations = [];
  const allCells = [];

  for (let r = 1; r < rows.length; r += 1) {
    for (let c = 0; c < rows[r].length; c += 1) {
      const val = rows[r][c];
      allCells.push(val);
      if (FORMULA_TRIGGER.test(val)) {
        violations.push({
          row: r + 1,
          column: header[c] || `col_${c}`,
          value: val,
        });
      }
    }
  }

  if (violations.length > 0) {
    throw new Error(
      `${filename} contains unguarded formula-trigger cell(s): ${JSON.stringify(violations)}`
    );
  }

  for (const snippet of expectedGuardedSnippets) {
    if (!allCells.some((cell) => cell === snippet)) {
      throw new Error(`${filename} missing expected guarded cell: ${snippet}`);
    }
  }

  console.log(
    `PASS ${filename}: ${rows.length - 1} data rows checked, 0 unguarded formula cells.`
  );
}

checkFile('accepted_intakes.csv', [
  '\'=HYPERLINK("https://example.com","click")',
  '\'+1-312-555-0144',
  "'@SUM(1,1)",
  "'-2+3 Example",
  "'-10+20",
]);

checkFile('rejected_intakes.csv', [
  "'=CMD|' /C calc'!A0",
]);
