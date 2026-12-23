/** Why a step got "check" / "needs review", in plain words (keys why_*; {n} filled in). Empty when it is OK or
 *  was skipped. Mirrors how the backend pipeline (pipeline/runner.py, cv.py) assigns the tiers. */
export function stageWhy(t: (k: string) => string, s: string, d: any): string[] {
  if (!d || d.status !== 'done' || !d.tier || d.tier === 'high') return []
  const i = d.info || {}
  const w = (k: string, n?: number | string) => t('why_' + k).replace('{n}', String(n ?? ''))
  const pct = (x: any) => Math.round(Number(x) * 100)
  switch (s) {
    case 'quality':
      return (i.flags || []).map((f: string) => w(f, Math.min(i.width || 0, i.height || 0)))
    case 'acceptance':
      // the document classifier (pipeline/docclass.py); OCR text only settles the cases it is unsure of
      if (d.method === 'docclass_v1' || d.method === 'docclass_v1_ocr') {
        if (d.tier === 'medium' && i.real_words != null) return [w('accept_by_text', i.real_words)]
        return [w('accept_model_unsure', pct(i.model_prob ?? 0))]
      }
      if (d.method === 'heuristic_v2_ocr') {
        if (d.tier === 'medium') return [w('accept_by_look', i.real_words)]
        return [i.real_words <= 2 ? w('accept_unreadable') : w('accept_few_words', i.real_words)]
      }
      return [w('accept_unsure')]
    case 'crop':
      if (i.reason === 'no_text_in_first_choice') return [w('crop_retry')]
      // the vote of the page models (pipeline/cropvote.py)
      if (i.reason === 'few_agree') return [w('crop_few_agree', i.agree).replace('{m}', String(i.found))]
      if (i.reason === 'half_page') return [w('crop_half_page')]
      if (i.reason === 'no_page_found') return [w('crop_not_found')]
      // a high score that still isn't "OK" means another outline came close
      return [i.score >= 0.75 ? w('crop_ambiguous') : w('crop_unclear')]
    case 'dewarp':
      return [w('dewarp_curved')]
    case 'orientation':
      if (i.reopened) return [w('orient_reopened')]
      // the orientation models (pipeline/docorient.py): low only when they contradict each other
      if (d.method === 'docorient_v1') return [i.conflict ? w('orient_models_disagree') : w('orient_unsure')]
      if (d.method === 'tesseract_osd') return [i.agree === false ? w('orient_disagree') : w('orient_weak')]
      if (d.method === 'ocr_4_rotations') {
        if ((i.best_score ?? 1) < 0.05) return [w('orient_no_text')]
        return [d.tier === 'medium' ? w('orient_guess') : w('orient_close')]
      }
      return []
    case 'deskew':
      return [i.reason === 'empty' ? w('deskew_empty') : w('deskew_weak')]
    case 'ocr':
      if (!i.n_words) return [w('ocr_none')]
      // low confidence, but the document classifier is sure (runner.py DOC_SURE): not sent to review
      if (i.doc_sure && i.mean_conf < 60) return [w('ocr_doc_sure', Math.round(i.mean_conf))]
      return [d.tier === 'low' ? w('ocr_low', Math.round(i.mean_conf)) : w('ocr_medium', Math.round(i.mean_conf))]
    case 'consistency':
      return [i.reopened_orientation ? w('cons_reopened') : w('cons_garbled', pct(i.valid_ratio))]
    default:
      return []
  }
}
