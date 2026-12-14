"""
URL configuration for Project project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from django_modules import views
from django_modules import workspace_api
from django_modules import document_upload
from django_modules import task_metrics, task_planning
from django_modules import agent_heartbeat
from django_modules import task_distribution
from django_modules import task_execution
from django_modules import project_control
from django_modules import docs_generation
from django_modules import final_check
from django_modules import project_run
from django_modules import agent_dashboard
from django_modules import document_splitting
from django_modules import project_download
from django_modules import manual_assignment
from django_modules import agent_registration

urlpatterns = [
    path('api/agents/<int:agent_id>/tasks/<int:task_id>/test-result/', task_distribution.test_result),
    path('api/agents/<int:agent_id>/execution-profile/', task_execution.profile, name='worker_execution_profile'),
    path('api/agents/<int:agent_id>/tasks/<int:task_id>/start/', task_execution.start, name='worker_task_start'),
    path('api/agents/<int:agent_id>/tasks/<int:task_id>/result/', task_execution.result, name='worker_task_result'),
    path('admin/', admin.site.urls),
    path('', views.index, name='index'),
    path('health/', views.health, name='health'),
    path('api/chat/', views.chat_api, name='chat_api'),
    path('api/chat', views.chat_api, name='chat_api_no_slash'),
    path('api/workspace/', workspace_api.workspace_detail, name='workspace'),
    path('api/workspace/import/', workspace_api.import_workspace, name='workspace_import'),
    path('api/documents/extract/', document_upload.extract, name='document_extract'),
    path('api/projects/', workspace_api.projects, name='projects'),
    path('api/projects/<int:project_id>/', workspace_api.project_detail, name='project_detail'),
    path('api/projects/<int:project_id>/sections/', document_splitting.project_sections_view, name='project_sections'),
    path('api/projects/<int:project_id>/repository/', project_download.project_repository, name='project_repository'),
    path('api/projects/<int:project_id>/download/', project_download.project_download, name='project_download'),
    path('api/tasks/<int:task_id>/metrics/', task_metrics.metrics_view, name='task_metrics'),
    path('api/projects/<int:project_id>/plans/', task_planning.project_plans, name='project_plans'),
    path('api/projects/<int:project_id>/plans/<uuid:plan_id>/', task_planning.plan_detail, name='plan_detail'),
    path('api/projects/<int:project_id>/plans/<uuid:plan_id>/integration/', task_planning.plan_integration, name='plan_integration'),
    path('api/projects/<int:project_id>/plans/<uuid:plan_id>/docs/', docs_generation.plan_docs_view, name='plan_docs'),
    path('api/projects/<int:project_id>/plans/<uuid:plan_id>/check/', final_check.plan_check, name='plan_check'),
    path('api/projects/<int:project_id>/plans/<uuid:plan_id>/run/', project_run.plan_run, name='plan_run'),
    path('api/projects/<int:project_id>/plans/<uuid:plan_id>/run/stop/', project_run.plan_run_stop, name='plan_run_stop'),
    path('api/projects/<int:project_id>/plans/<uuid:plan_id>/run/tests/', project_run.plan_run_tests, name='plan_run_tests'),
    path('api/projects/<int:project_id>/tasks/<int:task_id>/assignment/', manual_assignment.task_assignment, name='task_assignment'),
    path('api/projects/<int:project_id>/run/', project_control.project_run, name='project_run'),
    path('api/projects/<int:project_id>/docs/', docs_generation.project_docs, name='project_docs'),
    path('api/conversations/', workspace_api.conversations, name='conversations'),
    path('api/conversations/<uuid:conversation_id>/', workspace_api.conversation_detail, name='conversation_detail'),
    path('api/connections/', workspace_api.connections, name='connections'),
    path('api/connections/<uuid:connection_id>/', workspace_api.connection_detail, name='connection_detail'),
    path('api/agents/', workspace_api.agents, name='agents'),
    path('api/agents/comparison/', agent_dashboard.agent_comparison, name='agent_comparison'),
    path('api/agents/register/', agent_registration.register, name='agent_register'),
    path('api/agents/<int:agent_id>/', workspace_api.agent_detail, name='agent_detail'),
    path('api/agents/<int:agent_id>/heartbeat/', task_execution.for_worker()(agent_heartbeat.heartbeat), name='agent_heartbeat'),
    path('api/agents/<int:agent_id>/heartbeat', task_execution.for_worker()(agent_heartbeat.heartbeat), name='agent_heartbeat_no_slash'),
    path('api/agents/<int:agent_id>/next-task/', task_execution.for_worker()(task_distribution.next_task), name='agent_next_task'),
    path('api/agents/<int:agent_id>/next-task', task_execution.for_worker()(task_distribution.next_task), name='agent_next_task_no_slash'),
    path('api/master/', workspace_api.master, name='master'),
]

if settings.BROWSER_RELOAD:
    urlpatterns.append(path('__reload__/', include('django_browser_reload.urls')))
