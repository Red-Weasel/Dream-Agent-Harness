"""Session-local timers. These never execute a prompt on the tool-handler task."""
import json
from claude_agent_sdk import tool
from .context import ctx, ok, err


def _runtime():
    context = ctx()
    runtime = getattr(context, 'session_automation', None)
    if runtime is None or context.bot is not None:
        raise ValueError('Session scheduling is available only in a live Dream lead session')
    return runtime()


@tool('cron_create', 'Schedule a session-local prompt at a five-field local-time cron schedule. At most 50 jobs, seven-day lifetime. Runs only between lead turns under current permissions.',
      {'type':'object','properties':{'cron':{'type':'string'},'prompt':{'type':'string'},'recurring':{'type':'boolean','default':True}},'required':['cron','prompt'],'additionalProperties':False})
async def cron_create(args):
    try:
        runtime=_runtime();result=runtime.scheduler.create_cron(args['cron'],args['prompt'],args.get('recurring',True));runtime.changed();return ok(json.dumps(result))
    except (ValueError,TypeError,KeyError,OSError) as exc:return err(str(exc))


@tool('cron_list', 'List this Dream session’s timed jobs, IDs, next fire times and observed states. Does not contact a model.', {})
async def cron_list(args):
    try:return ok(json.dumps(_runtime().scheduler.listing()))
    except (ValueError,TypeError,KeyError,OSError) as exc:return err(str(exc))


@tool('cron_delete', 'Cancel one timed job in this Dream session by its eight-character ID. Cancels future runs; does not interrupt unrelated work.',
      {'type':'object','properties':{'id':{'type':'string'}},'required':['id'],'additionalProperties':False})
async def cron_delete(args):
    try:
        runtime=_runtime();result=runtime.scheduler.delete(args['id']);runtime.changed();return ok(json.dumps(result))
    except (ValueError,TypeError,KeyError,OSError) as exc:return err(str(exc))


@tool('schedule_wakeup', 'Only during the current self-paced loop iteration: schedule its next run 60–3600 seconds after completion, with a reason, or stop it. Cannot wake other jobs or start work now.',
      {'type':'object','properties':{'delay_seconds':{'type':'integer','minimum':60,'maximum':3600},'reason':{'type':'string','maxLength':1000},'stop':{'type':'boolean','default':False}},'additionalProperties':False})
async def schedule_wakeup(args):
    try:
        runtime=_runtime()
        if runtime.current_job is None:
            raise ValueError('schedule_wakeup is only available during a self-paced loop iteration')
        result=runtime.scheduler.schedule_wakeup(runtime.current_job,args.get('delay_seconds'),args.get('reason',''),args.get('stop',False))
        runtime.changed();return ok(json.dumps(result))
    except (ValueError,TypeError,KeyError,OSError) as exc:return err(str(exc))


AUTOMATION_TOOLS=[cron_create,cron_list,cron_delete,schedule_wakeup]
