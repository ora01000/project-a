import { useEffect, useRef, useState } from "react";

import type { AuthUser } from "../types/auth";
import type { AppView } from "../types/navigation";
import { hasAdminAccess } from "../types/user";
import { EventReportSubscriptionModal } from "./users/EventReportSubscriptionModal";
import {
  extendAuthSession,
  formatAuthSessionRemaining,
  formatUserLabel,
  getAuthSessionRemainingMs,
  SESSION_EXTEND_THRESHOLD_MS,
} from "../utils/authSession";
import { formatHeaderClock } from "../utils/datetime";
import { AboutModal } from "./AboutModal";
import { ConfirmDialog } from "./ConfirmDialog";
import { MockLlmSelectModal } from "./admin/MockLlmSelectModal";
import { PostmanDebugModal } from "./admin/PostmanDebugModal";
import { InventoryApiDebugModal } from "./admin/InventoryApiDebugModal";
import { WhatapEventTestModal } from "./admin/WhatapEventTestModal";
import { K8sInfraConfigModal } from "./admin/K8sInfraConfigModal";
import { MailServerConfigModal } from "./admin/MailServerConfigModal";
import { MailTestModal } from "./admin/MailTestModal";
import { ReceivedMailDebugModal } from "./admin/ReceivedMailDebugModal";
import { PlatformModeModal, platformModeLabel } from "./PlatformModeModal";
import { ProfileEditModal } from "./ProfileEditModal";
import { ReleaseNotesModal } from "./ReleaseNotesModal";
import { TableDebugModal } from "./TableDebugModal";
import { ThemeSettingsModal } from "./ThemeSettingsModal";
import { MonitorAreaOverlay, type MonitorAreaPreset } from "./admin/MonitorAreaOverlay";
import { WorkflowIcon } from "./workflow/WorkflowIcon";

interface MenuBarProps {
  activeView: AppView;
  /** Underlying dashboard/workflow/inventory while a modal overlay is open. */
  shellView?: "dashboard" | "workflow" | "inventory";
  user: AuthUser;
  onNavigate: (view: AppView) => void;
  onLogout: () => void;
  onUserUpdated: (user: AuthUser) => void;
}

function menuButtonClass(isActive: boolean): string {
  return `inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 transition ${
    isActive
      ? "bg-slate-800 text-slate-100"
      : "text-slate-200 hover:bg-slate-800 hover:text-slate-100"
  }`;
}

function menuItemClass(isActive = false): string {
  return `inline-flex w-full items-center gap-1.5 whitespace-nowrap px-3 py-2 text-left text-sm ${
    isActive ? "bg-slate-800 text-sky-200" : "text-slate-200 hover:bg-slate-800"
  }`;
}

export function MenuBar({
  activeView,
  shellView = "dashboard",
  user,
  onNavigate,
  onLogout,
  onUserUpdated,
}: MenuBarProps) {
  const [currentTime, setCurrentTime] = useState(() => formatHeaderClock(new Date()));
  const [showLogoutConfirm, setShowLogoutConfirm] = useState(false);
  const [sessionRemainingMs, setSessionRemainingMs] = useState(() => getAuthSessionRemainingMs());
  const [isExtendingSession, setIsExtendingSession] = useState(false);
  const [showAbout, setShowAbout] = useState(false);
  const [showReleaseNotes, setShowReleaseNotes] = useState(false);
  const [showThemeSettings, setShowThemeSettings] = useState(false);
  const [showTableDebug, setShowTableDebug] = useState(false);
  const [showPostmanDebug, setShowPostmanDebug] = useState(false);
  const [showMockLlmSelect, setShowMockLlmSelect] = useState(false);
  const [showWhatapEventTest, setShowWhatapEventTest] = useState(false);
  const [showInventoryApiDebug, setShowInventoryApiDebug] = useState(false);
  const [showK8sInfraConfig, setShowK8sInfraConfig] = useState(false);
  const [showMailServerConfig, setShowMailServerConfig] = useState(false);
  const [showMailTest, setShowMailTest] = useState(false);
  const [showReceivedMailDebug, setShowReceivedMailDebug] = useState(false);
  const [showEventReportSub, setShowEventReportSub] = useState(false);
  const [runtimeMode, setRuntimeMode] = useState<string>("mock");
  const [showProfileEdit, setShowProfileEdit] = useState(false);
  const [showPlatformMode, setShowPlatformMode] = useState(false);
  const [showSaveSuccess, setShowSaveSuccess] = useState(false);
  const [showAgentMenu, setShowAgentMenu] = useState(false);
  const [showUserMenu, setShowUserMenu] = useState(false);
  const [showSettingsMenu, setShowSettingsMenu] = useState(false);
  const [showAdminWorkMenu, setShowAdminWorkMenu] = useState(false);
  const [showAccountMenu, setShowAccountMenu] = useState(false);
  const [showMonitorAreaMenu, setShowMonitorAreaMenu] = useState(false);
  const [monitorAreaPreset, setMonitorAreaPreset] = useState<MonitorAreaPreset | null>(null);
  const agentMenuRef = useRef<HTMLDivElement>(null);
  const userMenuRef = useRef<HTMLDivElement>(null);
  const settingsMenuRef = useRef<HTMLDivElement>(null);
  const adminWorkMenuRef = useRef<HTMLDivElement>(null);
  const accountMenuRef = useRef<HTMLDivElement>(null);
  const userLabel = formatUserLabel(user);
  const isAdmin = hasAdminAccess(user.role);
  const isMockRuntime = runtimeMode === "mock" || runtimeMode === "local";

  useEffect(() => {
    const timer = window.setInterval(() => {
      setCurrentTime(formatHeaderClock(new Date()));
      setSessionRemainingMs(getAuthSessionRemainingMs());
    }, 1000);
    return () => window.clearInterval(timer);
  }, []);

  const canExtendSession =
    sessionRemainingMs > 0 && sessionRemainingMs <= SESSION_EXTEND_THRESHOLD_MS;

  const handleSessionExtend = () => {
    if (!canExtendSession || isExtendingSession) {
      return;
    }
    setIsExtendingSession(true);
    void extendAuthSession()
      .then(() => {
        setSessionRemainingMs(getAuthSessionRemainingMs());
      })
      .catch(() => {
        // 401 등은 fetch 인터셉터가 처리
      })
      .finally(() => {
        setIsExtendingSession(false);
      });
  };

  useEffect(() => {
    let cancelled = false;

    const loadRuntimeMode = async () => {
      try {
        const response = await fetch("/api/health");
        if (!response.ok) {
          return;
        }
        const health = (await response.json()) as { runtime_mode?: string };
        if (!cancelled) {
          setRuntimeMode(health.runtime_mode ?? "mock");
        }
      } catch {
        if (!cancelled) {
          setRuntimeMode("mock");
        }
      }
    };

    void loadRuntimeMode();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (!agentMenuRef.current?.contains(event.target as Node)) {
        setShowAgentMenu(false);
      }
      if (!userMenuRef.current?.contains(event.target as Node)) {
        setShowUserMenu(false);
      }
      if (!settingsMenuRef.current?.contains(event.target as Node)) {
        setShowSettingsMenu(false);
      }
      if (!adminWorkMenuRef.current?.contains(event.target as Node)) {
        setShowAdminWorkMenu(false);
        setShowMonitorAreaMenu(false);
      }
      if (!accountMenuRef.current?.contains(event.target as Node)) {
        setShowAccountMenu(false);
      }
    };
    window.addEventListener("mousedown", handleClickOutside);
    return () => window.removeEventListener("mousedown", handleClickOutside);
  }, []);

  const isAgentMenuActive =
    isAdmin && (activeView === "agent-assignment" || activeView === "agent-connections");


  const isUserManagementActive = activeView === "user-list" || showEventReportSub;
  const isOverlayView =
    activeView === "user-list" ||
    activeView === "agent-assignment" ||
    activeView === "agent-connections" ||
    activeView === "notice-board";
  const highlightedShell = isOverlayView ? shellView : activeView;

  return (
    <>
      <nav className="mb-1 flex shrink-0 flex-wrap items-center justify-between gap-2 px-1 py-1">
        <div className="flex flex-wrap items-center gap-1 text-sm">
          <button
            type="button"
            onClick={() => onNavigate("dashboard")}
            className={menuButtonClass(highlightedShell === "dashboard")}
          >
            <WorkflowIcon name="dashboard" size="sm" label="대시보드" />
            대시보드
          </button>
          <span className="text-slate-600">|</span>
          <button
            type="button"
            onClick={() => onNavigate("workflow")}
            className={menuButtonClass(highlightedShell === "workflow")}
          >
            <WorkflowIcon name="nodes" size="sm" label="작업 워크플로우" />
            작업 워크플로우
          </button>
          <span className="text-slate-600">|</span>
          <button
            type="button"
            onClick={() => onNavigate("inventory")}
            className={menuButtonClass(highlightedShell === "inventory")}
          >
            <WorkflowIcon name="inventory" size="sm" label="인벤토리 관리" />
            인벤토리 관리
          </button>
          <span className="text-slate-600">|</span>

          {isAdmin ? (
            <div ref={agentMenuRef} className="relative">
              <button
                type="button"
                onClick={() => setShowAgentMenu((current) => !current)}
                className={menuButtonClass(isAgentMenuActive)}
              >
                <WorkflowIcon name="agents" size="sm" label="에이전트" />
                에이전트 ▾
              </button>
              {showAgentMenu ? (
                <div className="absolute left-0 top-full z-20 mt-1 min-w-[160px] rounded-md border border-slate-700 bg-slate-900 py-1 shadow-lg">
                  <button
                    type="button"
                    onClick={() => {
                      onNavigate("agent-connections");
                      setShowAgentMenu(false);
                    }}
                    className={menuItemClass(activeView === "agent-connections")}
                  >
                    <WorkflowIcon name="connect" size="sm" label="에이전트 연결" />
                    에이전트 연결
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      onNavigate("agent-assignment");
                      setShowAgentMenu(false);
                    }}
                    className={menuItemClass(activeView === "agent-assignment")}
                  >
                    <WorkflowIcon name="distribute" size="sm" label="에이전트 할당" />
                    에이전트 할당
                  </button>
                </div>
              ) : null}
            </div>
          ) : null}

          {isAdmin ? <span className="text-slate-600">|</span> : null}

          <div ref={userMenuRef} className="relative">
            <button
              type="button"
              onClick={() => setShowUserMenu((current) => !current)}
              className={menuButtonClass(isUserManagementActive)}
            >
              <WorkflowIcon name="owner" size="sm" label="사용자 관리" />
              사용자 관리 ▾
            </button>
            {showUserMenu ? (
              <div className="absolute left-0 top-full z-20 mt-1 min-w-[160px] rounded-md border border-slate-700 bg-slate-900 py-1 shadow-lg">
                <button
                  type="button"
                  onClick={() => {
                    onNavigate("user-list");
                    setShowUserMenu(false);
                  }}
                  className={menuItemClass(activeView === "user-list")}
                >
                  <WorkflowIcon name="list" size="sm" label="사용자 조회" />
                  사용자 조회
                </button>
                {isAdmin ? (
                  <button
                    type="button"
                    onClick={() => {
                      setShowEventReportSub(true);
                      setShowUserMenu(false);
                    }}
                    className={menuItemClass(showEventReportSub)}
                  >
                    <WorkflowIcon name="mail" size="sm" label="이벤트 리포트 구독" />
                    이벤트 리포트 구독
                  </button>
                ) : null}
              </div>
            ) : null}
          </div>

          <span className="text-slate-600">|</span>

          <div ref={settingsMenuRef} className="relative">
            <button
              type="button"
              onClick={() => {
                setShowSettingsMenu((current) => !current);
                setShowAdminWorkMenu(false);
                setShowAgentMenu(false);
                setShowUserMenu(false);
                setShowAccountMenu(false);
              }}
              className={menuButtonClass(
                activeView === "notice-board" || showAbout || showReleaseNotes,
              )}
            >
              <WorkflowIcon name="about" size="sm" label="정보" />
              정보 ▾
            </button>
            {showSettingsMenu ? (
              <div className="absolute left-0 top-full z-20 mt-1 min-w-[160px] rounded-md border border-slate-700 bg-slate-900 py-1 shadow-lg">
                <button
                  type="button"
                  onClick={() => {
                    setShowSettingsMenu(false);
                    onNavigate("notice-board");
                  }}
                  className={menuItemClass(activeView === "notice-board")}
                >
                  <WorkflowIcon name="notice" size="sm" label="공지사항" />
                  공지사항
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setShowSettingsMenu(false);
                    setShowReleaseNotes(true);
                  }}
                  className={menuItemClass()}
                >
                  <WorkflowIcon name="history" size="sm" label="변경이력" />
                  변경이력
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setShowSettingsMenu(false);
                    setShowAbout(true);
                  }}
                  className={menuItemClass()}
                >
                  <WorkflowIcon name="about" size="sm" label="About" />
                  About
                </button>
              </div>
            ) : null}
          </div>

          {isAdmin ? (
            <>
              <span className="text-slate-600">|</span>
              <div ref={adminWorkMenuRef} className="relative">
                <button
                  type="button"
                  onClick={() => {
                    setShowAdminWorkMenu((current) => {
                      const next = !current;
                      if (!next) {
                        setShowMonitorAreaMenu(false);
                      }
                      return next;
                    });
                    setShowSettingsMenu(false);
                    setShowAgentMenu(false);
                    setShowUserMenu(false);
                    setShowAccountMenu(false);
                  }}
                  className={menuButtonClass(
                    showTableDebug ||
                      showPostmanDebug ||
                      showMockLlmSelect ||
                      showWhatapEventTest ||
                      showInventoryApiDebug ||
                      showK8sInfraConfig ||
                      showMailServerConfig ||
                      showMailTest ||
                      showReceivedMailDebug,
                  )}
                >
                  <WorkflowIcon name="settings" size="sm" label="관리자 작업" />
                  관리자 작업 ▾
                </button>
                {showAdminWorkMenu ? (
                  <div className="absolute left-0 top-full z-20 mt-1 min-w-[220px] rounded-md border border-slate-700 bg-slate-900 py-1 shadow-lg">
                    <button
                      type="button"
                      onClick={() => {
                        setShowAdminWorkMenu(false);
                        setShowPostmanDebug(true);
                      }}
                      className={menuItemClass()}
                    >
                      <WorkflowIcon name="api" size="sm" label="postman" />
                      postman
                    </button>
                    {isMockRuntime ? (
                      <button
                        type="button"
                        onClick={() => {
                          setShowAdminWorkMenu(false);
                          setShowMockLlmSelect(true);
                        }}
                        className={menuItemClass()}
                      >
                        <WorkflowIcon name="ai" size="sm" label="LLM 변경" />
                        (목업)LLM 변경
                      </button>
                    ) : null}
                    <button
                      type="button"
                      onClick={() => {
                        setShowAdminWorkMenu(false);
                        setShowWhatapEventTest(true);
                      }}
                      className={menuItemClass()}
                    >
                      <WorkflowIcon name="log" size="sm" label="Whatap 이벤트 테스트" />
                      Whatap 이벤트 테스트
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setShowAdminWorkMenu(false);
                        setShowInventoryApiDebug(true);
                      }}
                      className={menuItemClass()}
                    >
                      <WorkflowIcon name="api" size="sm" label="인벤토리 정보조회" />
                      인벤토리 정보조회(디버깅)
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setShowAdminWorkMenu(false);
                        setShowK8sInfraConfig(true);
                      }}
                      className={menuItemClass()}
                    >
                      <WorkflowIcon name="nodes" size="sm" label="인프라 구성" />
                      인프라 구성
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setShowAdminWorkMenu(false);
                        setShowMailServerConfig(true);
                      }}
                      className={menuItemClass()}
                    >
                      <WorkflowIcon name="mail" size="sm" label="메일 서버 설정" />
                      메일 서버 설정
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setShowAdminWorkMenu(false);
                        setShowMailTest(true);
                      }}
                      className={menuItemClass()}
                    >
                      <WorkflowIcon name="send" size="sm" label="테스트 메일 발송" />
                      테스트 메일 발송(디버깅)
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setShowAdminWorkMenu(false);
                        setShowReceivedMailDebug(true);
                      }}
                      className={menuItemClass()}
                    >
                      <WorkflowIcon name="mail" size="sm" label="수신메일 목록" />
                      수신메일 목록(디버깅)
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setShowAdminWorkMenu(false);
                        setShowMonitorAreaMenu(false);
                        setShowTableDebug(true);
                      }}
                      className={menuItemClass()}
                    >
                      <WorkflowIcon name="list" size="sm" label="테이블 조회" />
                      테이블 조회(디버깅)
                    </button>
                    <div className="relative">
                      <button
                        type="button"
                        onClick={() => setShowMonitorAreaMenu((current) => !current)}
                        className={`flex w-full items-center justify-between gap-3 whitespace-nowrap px-3 py-2 text-left text-sm ${
                          showMonitorAreaMenu
                            ? "bg-slate-800 text-sky-200"
                            : "text-slate-200 hover:bg-slate-800"
                        }`}
                      >
                        <span className="inline-flex items-center gap-1.5">
                          <WorkflowIcon name="fullscreen" size="sm" label="모니터 영역" />
                          모니터 영역
                        </span>
                        <span className="text-slate-500">▸</span>
                      </button>
                      {showMonitorAreaMenu ? (
                        <div className="absolute left-full top-0 z-30 ml-1 min-w-[120px] rounded-md border border-slate-700 bg-slate-900 py-1 shadow-lg">
                          {(["FHD", "QHD", "4K"] as MonitorAreaPreset[]).map((preset) => (
                            <button
                              key={preset}
                              type="button"
                              onClick={() => {
                                setShowAdminWorkMenu(false);
                                setShowMonitorAreaMenu(false);
                                setMonitorAreaPreset(preset);
                              }}
                              className={menuItemClass()}
                            >
                              {preset}
                            </button>
                          ))}
                        </div>
                      ) : null}
                    </div>
                  </div>
                ) : null}
              </div>
            </>
          ) : null}
        </div>

        <div className="flex flex-wrap items-center gap-2.5 text-sm text-slate-300">
          <div className="flex items-center gap-2">
            <span
              className={`inline-flex items-center rounded-md border px-2.5 py-1 text-xs font-medium ${
                user.current_prod_mode === 2
                  ? "border-rose-700/80 bg-rose-950/40 text-rose-100"
                  : "border-sky-700/80 bg-sky-950/40 text-sky-100"
              }`}
              title="현재 관리 플랫폼"
            >
              {platformModeLabel(user.current_prod_mode)}
            </span>
            <time
              className="flex flex-col items-end leading-tight text-slate-400"
              title={`${currentTime.dateLine} ${currentTime.timeLine}`}
            >
              <span className="text-[10px] tracking-tight">{currentTime.dateLine}</span>
              <span className="font-mono text-xs tabular-nums text-slate-300">
                {currentTime.timeLine}
              </span>
            </time>
            <button
              type="button"
              disabled={!canExtendSession || isExtendingSession}
              onClick={handleSessionExtend}
              title={
                canExtendSession
                  ? "세션 만료 전 연장 (클릭)"
                  : "세션 만료까지 남은 시간 (5분 이하일 때 연장 가능)"
              }
              className={`inline-flex items-center gap-1 rounded-md border px-2.5 py-1 font-mono text-xs transition ${
                canExtendSession
                  ? "border-amber-600/80 bg-amber-950/40 text-amber-100 hover:bg-amber-900/50 disabled:opacity-50"
                  : "cursor-default border-slate-700 text-slate-500 disabled:opacity-100"
              }`}
            >
              <WorkflowIcon name="session" size="xs" label="세션" />
              {formatAuthSessionRemaining(sessionRemainingMs)}
            </button>
          </div>

          <div ref={accountMenuRef} className="relative">
            <button
              type="button"
              onClick={() => {
                setShowAccountMenu((current) => !current);
                setShowAgentMenu(false);
                setShowUserMenu(false);
                setShowSettingsMenu(false);
                setShowAdminWorkMenu(false);
              }}
              className={`inline-flex h-8 w-8 items-center justify-center rounded-md border transition ${
                showAccountMenu
                  ? "border-sky-600 bg-slate-800 text-sky-100"
                  : "border-slate-700 text-slate-200 hover:bg-slate-800"
              }`}
              title={userLabel}
              aria-label="사용자 메뉴"
              aria-expanded={showAccountMenu}
              aria-haspopup="menu"
            >
              <WorkflowIcon name="owner" size="sm" label="사용자" />
            </button>
            {showAccountMenu ? (
              <div
                role="menu"
                className="absolute right-0 top-full z-30 mt-1 min-w-[220px] rounded-md border border-slate-700 bg-slate-900 py-1 shadow-lg"
              >
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    setShowAccountMenu(false);
                    setShowProfileEdit(true);
                  }}
                  className={menuItemClass()}
                  title="개인정보 수정"
                >
                  <WorkflowIcon name="owner" size="sm" label="프로필" />
                  <span className="min-w-0 truncate">{userLabel}</span>
                </button>
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    setShowAccountMenu(false);
                    setShowThemeSettings(true);
                  }}
                  className={menuItemClass()}
                >
                  <WorkflowIcon name="theme" size="sm" label="화면 테마" />
                  화면 테마
                </button>
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    setShowAccountMenu(false);
                    setShowPlatformMode(true);
                  }}
                  className={menuItemClass()}
                >
                  <WorkflowIcon name="platform" size="sm" label="관리 플랫폼 선택" />
                  관리 플랫폼 선택
                </button>
                <div className="my-1 border-t border-slate-700" role="separator" />
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    setShowAccountMenu(false);
                    setShowLogoutConfirm(true);
                  }}
                  className={menuItemClass()}
                >
                  <WorkflowIcon name="logout" size="sm" label="로그아웃" />
                  로그아웃
                </button>
              </div>
            ) : null}
          </div>
        </div>
      </nav>

      {showLogoutConfirm ? (
        <ConfirmDialog
          title="로그아웃"
          message="로그아웃 하시겠습니까?"
          confirmLabel="예"
          cancelLabel="아니오"
          onCancel={() => setShowLogoutConfirm(false)}
          onConfirm={() => {
            setShowLogoutConfirm(false);
            onLogout();
          }}
        />
      ) : null}

      {showThemeSettings ? (
        <ThemeSettingsModal
          user={user}
          onUserUpdated={onUserUpdated}
          onClose={() => setShowThemeSettings(false)}
        />
      ) : null}
      {monitorAreaPreset && isAdmin ? (
        <MonitorAreaOverlay
          preset={monitorAreaPreset}
          onDone={() => setMonitorAreaPreset(null)}
        />
      ) : null}
      {showAbout ? <AboutModal onClose={() => setShowAbout(false)} /> : null}
      {showReleaseNotes ? <ReleaseNotesModal onClose={() => setShowReleaseNotes(false)} /> : null}
      {showPostmanDebug && isAdmin ? (
        <PostmanDebugModal viewerRole={user.role} onClose={() => setShowPostmanDebug(false)} />
      ) : null}
      {showMockLlmSelect && isAdmin && isMockRuntime ? (
        <MockLlmSelectModal viewerRole={user.role} onClose={() => setShowMockLlmSelect(false)} />
      ) : null}
      {showTableDebug && isAdmin ? (
        <TableDebugModal onClose={() => setShowTableDebug(false)} />
      ) : null}
      {showWhatapEventTest && isAdmin ? (
        <WhatapEventTestModal viewerRole={user.role} onClose={() => setShowWhatapEventTest(false)} />
      ) : null}
      {showInventoryApiDebug && isAdmin ? (
        <InventoryApiDebugModal
          viewerRole={user.role}
          onClose={() => setShowInventoryApiDebug(false)}
        />
      ) : null}
      {showK8sInfraConfig && isAdmin ? (
        <K8sInfraConfigModal viewerRole={user.role} onClose={() => setShowK8sInfraConfig(false)} />
      ) : null}
      {showMailServerConfig && isAdmin ? (
        <MailServerConfigModal
          viewerRole={user.role}
          onClose={() => setShowMailServerConfig(false)}
        />
      ) : null}
      {showMailTest && isAdmin ? (
        <MailTestModal viewerRole={user.role} onClose={() => setShowMailTest(false)} />
      ) : null}
      {showReceivedMailDebug && isAdmin ? (
        <ReceivedMailDebugModal
          viewerRole={user.role}
          onClose={() => setShowReceivedMailDebug(false)}
        />
      ) : null}
      {showEventReportSub && isAdmin ? (
        <EventReportSubscriptionModal
          viewerRole={user.role}
          onClose={() => setShowEventReportSub(false)}
        />
      ) : null}
      {showProfileEdit ? (
        <ProfileEditModal
          user={user}
          onClose={() => setShowProfileEdit(false)}
          onSaved={(updated) => {
            onUserUpdated(updated);
            setShowProfileEdit(false);
            setShowSaveSuccess(true);
          }}
        />
      ) : null}
      {showPlatformMode ? (
        <PlatformModeModal
          user={user}
          onClose={() => setShowPlatformMode(false)}
          onChanged={onUserUpdated}
        />
      ) : null}
      {showSaveSuccess ? (
        <ConfirmDialog
          title="저장 완료"
          message="개인정보가 저장되었습니다."
          confirmLabel="확인"
          cancelLabel="닫기"
          onCancel={() => setShowSaveSuccess(false)}
          onConfirm={() => setShowSaveSuccess(false)}
        />
      ) : null}
    </>
  );
}
