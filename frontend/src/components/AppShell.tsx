import { ApartmentOutlined, BarChartOutlined, BookOutlined, CheckSquareOutlined, FileDoneOutlined, UploadOutlined, TeamOutlined } from '@ant-design/icons'
import { Layout, Menu, Typography } from 'antd'
import type { ReactNode } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { TeachingAccount, useTeachingAccess } from './TeachingAccess'
import { accountHome } from '../utils/authNavigation'

const { Header, Content } = Layout

export function AppShell({ children }: { children: ReactNode }) {
  const location = useLocation()
  const { teacher } = useTeachingAccess()
  const isAdmin = teacher?.is_admin === true
  const selected = location.pathname.startsWith('/admin/') ? 'admin' : location.pathname.startsWith('/analytics') ? 'analytics' : location.pathname.startsWith('/knowledge-exam-tree') ? 'knowledge-exam-tree' : location.pathname.startsWith('/question-imports') ? 'imports' : location.pathname.startsWith('/grading') || location.pathname.endsWith('/grading') ? 'grading' : location.pathname.startsWith('/classes') ? 'classes' : location.pathname.startsWith('/students') ? 'students' :
    location.pathname.startsWith('/assignments') || location.pathname.startsWith('/paper-instances') ? 'assignments' : 'questions'
  return (
    <Layout className="app-layout">
      <Header className="app-header">
        <Link to={accountHome(isAdmin)} className="brand" aria-label="返回首页">
          <span className="brand-mark">∑</span>
          <span>
            <Typography.Text className="brand-title">数学教学 Agent</Typography.Text>
            <Typography.Text className="brand-subtitle">数学教学与管理</Typography.Text>
          </span>
        </Link>
        <Menu
          theme="dark"
          mode="horizontal"
          selectedKeys={[selected]}
          items={[
            ...(isAdmin ? [{ key: 'admin', icon: <ApartmentOutlined />, label: <Link to="/admin/overview">管理</Link> }] : []),
            { key: 'analytics', icon: <BarChartOutlined />, label: <Link to="/analytics">学情</Link> },
            { key: 'questions', icon: <BookOutlined />, label: <Link to="/questions">题库</Link> },
            { key: 'knowledge-exam-tree', icon: <ApartmentOutlined />, label: <Link to="/knowledge-exam-tree">知识点-考点树</Link> },
            { key: 'imports', icon: <UploadOutlined />, label: <Link to="/question-imports">批量导入</Link> },
            { key: 'students', icon: <TeamOutlined />, label: <Link to="/students">学生</Link> },
            { key: 'classes', icon: <ApartmentOutlined />, label: <Link to="/classes">班级</Link> },
            { key: 'assignments', icon: <FileDoneOutlined />, label: <Link to="/assignments">组卷</Link> },
            { key: 'grading', icon: <CheckSquareOutlined />, label: <Link to="/grading">批改</Link> },
          ]}
        />
      </Header>
      <Content className="app-content"><TeachingAccount />{children}</Content>
    </Layout>
  )
}
