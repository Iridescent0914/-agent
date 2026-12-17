export interface AnswerUploadImage {
  batch_id?: string
  id: string
  file_index: number
  filename: string
  status: string
  revision_no: number
  attempt_count: number
  error_code: string | null
  error_message: string | null
  observed_identity: { instance_code: string | null; page_no: number | null; total_pages: number | null } | null
  paper_instance_id: string | null
  student_code: string | null
  student_name: string | null
  artifact_id: string | null
  page_no: number | null
  image_url: string | null
  can_retry: boolean
  can_use: boolean
  can_ignore: boolean
}

export interface AnswerUploadSummary {
  workflow_status?: string
  retrying_count?: number
  paper_instance_id?: string | null
  id: string
  status: string
  expected_count: number
  uploaded_count: number
  matched_count: number
  duplicate_count: number
  ignored_count: number
  attention_count: number
  pending_count: number
  synthetic: boolean
  created_at: string
}

export interface AnswerUploadBatch extends AnswerUploadSummary {
  auto_resume_pending?: boolean
  grading_run_id?: string | null
  assignment_id: string
  images: AnswerUploadImage[]
}

export interface AnswerUploadStudent {
  submission_id?: string | null
  grading_status?: 'unsubmitted' | 'needs_review' | 'completed'
  paper_instance_id: string
  student_code: string
  student_name: string
  instance_code: string
  version_no: number
  collected: boolean
  artifacts: Array<{
    artifact_id: string
    artifact_code: string
    total_pages: number
    uploaded_count: number
    missing_page_nos: number[]
    recognition_url: string
  }>
}

export interface AnswerUploadOverview {
  unfinished_uploads?: Array<AnswerUploadSummary & { operation_id: string; external_images_reviewed: boolean;
    uploaded_files: Array<{ file_index: number; filename: string }> }>
  assignment_id: string
  title: string
  configuration: { provider: string; synthetic: boolean; error_code: string | null }
  max_images: number
  max_file_bytes: number
  max_batch_bytes: number
  budget: { calls: number; max_calls: number; estimated_cost_cny: number; max_budget_cny: number }
  batches: AnswerUploadSummary[]
  students: AnswerUploadStudent[]
  collected_student_count: number
}
