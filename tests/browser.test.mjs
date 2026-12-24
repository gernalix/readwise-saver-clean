import test from 'node:test';
import assert from 'node:assert/strict';
import {normalizedUrl,compareParagraphs} from '../browser.mjs';
test('canonical normalization and credentials rejected',()=>{
 assert.equal(normalizedUrl('https://www.press.test/a/amp/?x=1'),'press.test/a');
 const url = new URL('https://www.press.test/a');
 url.username = 'fixture';
 url.password = 'example';
 assert.throws(()=>normalizedUrl(url.href));
});
test('all substantive paragraphs must match',()=>{
 const a=['Questo è un paragrafo di prova abbastanza lungo da essere considerato sostanziale.','Altro paragrafo con abbastanza parole per verificare correttamente il confronto nel documento finale.'];
 const v=compareParagraphs(a,[a[0]]);
 assert.equal(v.sourceParagraphs,2);assert.equal(v.matchedParagraphs,1);
 assert.equal(compareParagraphs(a,a).matchedParagraphs,2);
});
