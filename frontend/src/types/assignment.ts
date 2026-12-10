import type { AssetInfo, Page } from './index'
import type { Recommendation, RecommendationParams, RecommendedQuestion } from './profile'

export interface RequiredQuestionFilter {
  knowledge_point_codes: string[]
  exam_point_ids?: string[]
  core_literacies: string[]
  difficulty_counts: Record<string, number>
}

export interface PersonalizedQuestionFilter {
  knowledge_point_codes: string[]
  primary_competency?: string | null
  question_count: 3
}

export interface HistoryQuestionFilter {
  assignment_id?: string | null
}

export interface AssignmentFilterConfig {
  grade_codes: string[]
  chapter_codes: string[]
  required: RequiredQuestionFilter
  personalized: PersonalizedQuestionFilter
  history: HistoryQuestionFilter
}

export interface PersonalizedDifficultyDiagnostic {
  difficulty: number
  requested_count: number
  exact_candidate_count: number
  ready_candidate_count: number
  available_candidate_count: number
  selected_count: number
  shortfall: number
  reason_codes: string[]
}

export interface PersonalizedSelectionPreview {
  literacy_name: string
  literacy_score: number
  score_source: 'computed'
  rule_version: string
  base_star: number
  target_stars: number[]
  requested_count: number
  selected_count: number
  shortfall: number
  status: 'ready' | 'insufficient_candidates'
  diagnostics: PersonalizedDifficultyDiagnostic[]
  reused_question_count: number
  max_class_usage_count: number
}

export interface AssignmentPreviewStudent {
  student_id: string
  student_code: string
  student_name: string
  recommendation: Recommendation
  personalized: PersonalizedSelectionPreview | null
}

export interface AssignmentPreview {
  as_of: string
  student_count: number
  ready_count: number
  shortfall_student_count: number
  personalized_reused_question_count: number
  personalized_max_class_usage_count: number
  students: AssignmentPreviewStudent[]
}

export interface WeeklySummaryKnowledgePoint {
  knowledge_point_code: string
  knowledge_point_name: string
  evidence: Array<{ attempt_id: string; revision_no: number }>
}

export interface WeeklySummaryStudentPreview {
  student_id: string
  student_code: string
  student_name: string
  false_knowledge_points: WeeklySummaryKnowledgePoint[]
  requested_count: number
  selected_count: number
  shortfall: number
  status: 'no_review_needed' | 'ready' | 'insufficient_candidates'
  items: RecommendedQuestion[]
}

export interface WeeklySummaryPreview {
  as_of: string
  student_count: number
  paper_student_count: number
  ready_count: number
  shortfall_student_count: number
  source_assignment_ids: string[]
  involved_knowledge_point_codes: string[]
  students: WeeklySummaryStudentPreview[]
}

export interface AssignmentRequest {
  class_id: string
  student_scope: 'selected' | 'all_class'
  student_ids: string[]
  recommendation_parameters: RecommendationParams
  filter_config?: AssignmentFilterConfig
}

export interface PaperSummary {
  id: string
  assignment_id: string
  student_id: string
  student_code: string
  student_name: string
  version_no: number
  status: 'draft' | 'published'
  item_count: number
  requested_count: number | null
  shortfall: number | null
  edit_revision: number
  instance_code: string | null
  supersedes_instance_id: string | null
  superseded_by_instance_id: string | null
  is_active: boolean
  has_graded_attempts: boolean
  can_withdraw: boolean
  withdraw_block_reason: string | null
  invalidated_at: string | null
  invalidation_type: 'withdrawn' | 'superseded' | null
  invalidation_reason: string | null
  invalidated_by: string | null
  created_at: string
  published_at: string | null
}

export interface AssignmentListItem {
  id: string
  title: string
  class_id: string | null
  class_name: string | null
  chapter_code: string
  assignment_type: string
  student_count: number
  draft_count: number
  published_count: number
  invalidated_count: number
  created_at: string
}

export interface AssignmentDetail extends AssignmentListItem {
  teaching_scope: Record<string, unknown>
  generation_config: Record<string, unknown> | null
  papers: PaperSummary[]
}

export interface PersonalizedInitialSelectionAudit {
  question_id: string
  original_qid?: string | null
  reason_text: string
  reason_codes: string[]
  selected_at?: string | null
  class_usage_count: number
}

export interface PersonalizedReplacementAudit {
  sequence_no: number
  replaced_at: string
  previous_question_id: string
  previous_original_qid?: string | null
  replacement_question_id: string
  replacement_original_qid?: string | null
  reason_text: string
  reason_codes: string[]
  class_usage_count_at_replacement: number
}

export interface PaperItem {
  id: string
  question_id: string
  order_no: number
  question_snapshot: {
    original_qid?: string
    question_text?: string
    question_type?: string
    difficulty?: number
    assets?: Array<{ path: string }>
  }
  options_snapshot: unknown
  answer_snapshot: unknown
  answer_rule_snapshot: Record<string, unknown>
  knowledge_point_snapshot: { id: string; name: string }
  assets: AssetInfo[]
  selection_audit: (RecommendedQuestion & {
    source?: string
    initial_selection?: PersonalizedInitialSelectionAudit
    replacement_history?: PersonalizedReplacementAudit[]
  }) | null
}

export interface PaperInstance extends PaperSummary {
  recommendation_audit: (Recommendation & { schema_version?: string; personalized?: PersonalizedSelectionPreview | null }) | null
  edit_history: Array<Record<string, unknown>>
  items: PaperItem[]
}

export interface AlternativeDiagnostic {
  source_module: string
  target_difficulty: number | null
  literacy_name: string | null
  scope_candidate_count: number
  literacy_matched_count: number
  ready_candidate_count: number
  excluded_current_paper_count: number
  excluded_recent_count: number
  available_candidate_count: number
  reason_codes: string[]
  message: string
}
export interface Alternatives { items: RecommendedQuestion[]; diagnostic: AlternativeDiagnostic | null }
export type AssignmentPage = Page<AssignmentListItem>
