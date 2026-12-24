import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { AuthGate } from '@/components/auth/AuthGate';
import { AppLayout } from '@/components/layout/AppLayout';
import { DashboardPage } from '@/pages/Dashboard/DashboardPage';
import { ChatPage } from '@/pages/Chat/ChatPage';
import { HistoryPage } from '@/pages/History/HistoryPage';
import { ArchitecturePage } from '@/pages/Architecture/ArchitecturePage';

export default function App() {
  return (
    <BrowserRouter>
      <AuthGate>
        <Routes>
          <Route path="/" element={<AppLayout />}>
            <Route index element={<Navigate to="/dashboard" replace />} />
            <Route path="dashboard" element={<DashboardPage />} />
            <Route path="chat" element={<ChatPage />} />
            <Route path="chat/:conversationId" element={<ChatPage />} />
            <Route path="history" element={<HistoryPage />} />
            <Route path="architecture" element={<ArchitecturePage />} />
            <Route path="*" element={<Navigate to="/dashboard" replace />} />
          </Route>
        </Routes>
      </AuthGate>
    </BrowserRouter>
  );
}
