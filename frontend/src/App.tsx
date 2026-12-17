import { Skeleton } from 'antd'
import { lazy, Suspense } from 'react'
import { Navigate, Outlet, Route, Routes } from 'react-router-dom'
import { AppShell } from './components/AppShell'
import { TeachingAccess, TeachingAccessProvider, useTeachingAccess } from './components/TeachingAccess'
import { AuthPage } from './pages/AuthPage'
import { AdministratorAccess } from './components/AdministratorAccess'
import { accountHome } from './utils/authNavigation'
import { PasswordPage } from './pages/PasswordPage'

const ClassAnalyticsPage = lazy(() => import('./pages/ClassAnalyticsPage').then((module) => ({ default: module.ClassAnalyticsPage })))
const AssignmentCreatePage = lazy(() => import('./pages/AssignmentCreatePage').then((module) => ({ default: module.AssignmentCreatePage })))
const WeeklySummaryCreatePage = lazy(() => import('./pages/WeeklySummaryCreatePage').then((module) => ({ default: module.WeeklySummaryCreatePage })))
const AssignmentDetailPage = lazy(() => import('./pages/AssignmentDetailPage').then((module) => ({ default: module.AssignmentDetailPage })))
const AssignmentAnswerUploadPage = lazy(() => import('./pages/AssignmentAnswerUploadPage').then((module) => ({ default: module.AssignmentAnswerUploadPage })))
const AssignmentListPage = lazy(() => import('./pages/AssignmentListPage').then((module) => ({ default: module.AssignmentListPage })))
const PaperInstancePage = lazy(() => import('./pages/PaperInstancePage').then((module) => ({ default: module.PaperInstancePage })))
const PaperPrintPage = lazy(() => import('./pages/PaperPrintPage').then((module) => ({ default: module.PaperPrintPage })))
const RecognitionPage = lazy(() => import('./pages/RecognitionPage').then((module) => ({ default: module.RecognitionPage })))
const GradingQueuePage = lazy(() => import('./pages/GradingQueuePage').then((module) => ({ default: module.GradingQueuePage })))
const AssignmentGradingPage = lazy(() => import('./pages/AssignmentGradingPage').then((module) => ({ default: module.AssignmentGradingPage })))
const PaperGradingPage = lazy(() => import('./pages/PaperGradingPage').then((module) => ({ default: module.PaperGradingPage })))
const QuestionDetailPage = lazy(() => import('./pages/QuestionDetailPage').then((module) => ({ default: module.QuestionDetailPage })))
const QuestionListPage = lazy(() => import('./pages/QuestionListPage').then((module) => ({ default: module.QuestionListPage })))
const KnowledgeExamTreePage = lazy(() => import('./pages/KnowledgeExamTreePage').then((module) => ({ default: module.KnowledgeExamTreePage })))
const ImportAccessPage = lazy(() => import('./pages/ImportAccessPage').then((module) => ({ default: module.ImportAccessPage })))
const StudentDetailPage = lazy(() => import('./pages/StudentDetailPage').then((module) => ({ default: module.StudentDetailPage })))
const StudentListPage = lazy(() => import('./pages/StudentListPage').then((module) => ({ default: module.StudentListPage })))
const ClassManagementPage = lazy(() => import('./pages/ClassManagementPage').then((module) => ({ default: module.ClassManagementPage })))
const AdminInvitationsPage = lazy(() => import('./pages/AdminInvitationsPage').then((module) => ({ default: module.AdminInvitationsPage })))
const AdminOverviewPage = lazy(() => import('./pages/AdminOverviewPage').then((module) => ({ default: module.AdminOverviewPage })))

function AccountHome() {
  const { teacher } = useTeachingAccess()
  return <Navigate to={accountHome(teacher?.is_admin === true)} replace />
}

export default function App() {
  return (
    <TeachingAccessProvider>
      <Suspense fallback={<Skeleton active paragraph={{ rows: 10 }} />}>
        <Routes>
          <Route path="/login" element={<AuthPage />} />
          <Route path="/register" element={<AuthPage registering />} />
          <Route path="/reset-password" element={<PasswordPage recovery />} />
          <Route element={<TeachingAccess><AppShell><Outlet /></AppShell></TeachingAccess>}>
          <Route path="/" element={<AccountHome />} />
          <Route path="/account/security" element={<PasswordPage />} />
          <Route path="/questions" element={<QuestionListPage />} />
          <Route path="/question-imports" element={<ImportAccessPage />} />
          <Route path="/questions/:questionId" element={<QuestionDetailPage />} />
          <Route path="/knowledge-exam-tree" element={<KnowledgeExamTreePage />} />
          <Route path="/analytics" element={<ClassAnalyticsPage />} />
          <Route path="/students" element={<StudentListPage />} />
          <Route path="/classes" element={<ClassManagementPage />} />
          <Route path="/admin/invitations" element={<AdministratorAccess><AdminInvitationsPage /></AdministratorAccess>} />
          <Route path="/admin/overview" element={<AdministratorAccess><AdminOverviewPage /></AdministratorAccess>} />
          <Route path="/students/:studentId" element={<StudentDetailPage />} />
          <Route path="/assignments" element={<AssignmentListPage />} />
          <Route path="/assignments/new" element={<AssignmentCreatePage />} />
          <Route path="/assignments/weekly-summary/new" element={<WeeklySummaryCreatePage />} />
          <Route path="/assignments/:assignmentId" element={<AssignmentDetailPage />} />
          <Route path="/assignments/:assignmentId/answer-uploads" element={<AssignmentAnswerUploadPage />} />
          <Route path="/paper-instances/:paperInstanceId/print" element={<PaperPrintPage />} />
          <Route path="/paper-instances/:paperInstanceId/recognize" element={<RecognitionPage />} />
          <Route path="/paper-instances/:paperInstanceId" element={<PaperInstancePage />} />
          <Route path="/grading" element={<GradingQueuePage />} />
          <Route path="/grading/assignments/:assignmentId" element={<AssignmentGradingPage />} />
          <Route path="/paper-instances/:paperInstanceId/grading" element={<PaperGradingPage />} />
          <Route path="*" element={<AccountHome />} />
          </Route>
        </Routes>
      </Suspense>
    </TeachingAccessProvider>
  )
}
