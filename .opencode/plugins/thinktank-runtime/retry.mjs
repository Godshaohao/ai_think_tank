// V2 promise hook adapter; never adds retries or replays streams.
export function decide(event) {
 const {attempt,error,decision}=event;
 if (!Number.isInteger(attempt)||attempt<2||!decision||typeof decision.retry!=='boolean') return {action:'UNSUPPORTED'};
 if (!decision.retry) return {action:'KEEP',decision};
 const status=error?.status;
 const transient=[408,429,500,502,503,504].includes(status)||(!status&&/^(provider\.transport)$/.test(error?.type??'')&&/ECONNRESET|ETIMEDOUT|socket connection was closed|timeout/i.test(error?.message??''));
 if (!transient||attempt>=3) return {action:'STOP',decision:{retry:false}};
 const delay=Number.isFinite(decision.delay)&&decision.delay>=0?decision.delay:0;
 return {action:'BACKOFF',decision:{retry:true,delay:Math.max(delay,status===429?10000:2000)}};
}
