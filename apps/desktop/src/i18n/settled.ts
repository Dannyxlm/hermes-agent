export interface SettledTranslations {
  settle: string
  unsettle: string
  settled: string
  settledCount: (count: number) => string
  settleWhenDone: string
  cancelSettleWhenDone: string
  settleWithWorkers: (count: number) => string
  settleAllRead: string
  showSettled: string
  showMore: string
  loading: string
  empty: string
  settledToast: string
  settledWithWorkersToast: (count: number) => string
  settledReadToast: (count: number) => string
  willSettleWhenDone: string
  canceledSettleWhenDone: string
  unsettledToast: string
  pendingAskBlocked: string
  settleFailed: string
  unsettleFailed: string
  undo: string
  undoFailed: string
  dropToSettle: string
  dropToUnsettle: string
}

export const settledTranslations: Record<
  'en' | 'fr' | 'de' | 'es' | 'ja' | 'zh' | 'zhHant' | 'ar' | 'ru',
  SettledTranslations
> = {
  en: {
    settle: 'Settle',
    unsettle: 'Unsettle',
    settled: 'Settled',
    settledCount: count => `Settled (${count})`,
    settleWhenDone: 'Settle when done',
    cancelSettleWhenDone: 'Cancel settle when done',
    settleWithWorkers: count => (count === 1 ? 'Settle + 1 finished worker' : `Settle + ${count} finished workers`),
    settleAllRead: 'Settle all read',
    showSettled: 'Show settled',
    showMore: 'Show more',
    loading: 'Loading settled…',
    empty: 'No settled chats',
    settledToast: 'Chat settled',
    settledWithWorkersToast: count => (count === 1 ? 'Settled chat + 1 worker' : `Settled chat + ${count} workers`),
    settledReadToast: count => (count === 1 ? 'Settled 1 read chat' : `Settled ${count} read chats`),
    willSettleWhenDone: 'Will settle when done',
    canceledSettleWhenDone: 'Canceled settle when done',
    unsettledToast: 'Returned to active chats',
    pendingAskBlocked: 'Answer the pending request before settling this chat.',
    settleFailed: 'Could not settle chat',
    unsettleFailed: 'Could not unsettle chat',
    undo: 'Undo',
    undoFailed: 'Could not undo',
    dropToSettle: 'Drop to settle',
    dropToUnsettle: 'Drop to unsettle'
  },
  fr: {
    settle: 'Clore',
    unsettle: 'Rouvrir',
    settled: 'Clos',
    settledCount: count => `Clos (${count})`,
    settleWhenDone: 'Clore à la fin',
    cancelSettleWhenDone: 'Annuler la clôture à la fin',
    settleWithWorkers: count =>
      count === 1 ? 'Clore + 1 sous-tâche terminée' : `Clore + ${count} sous-tâches terminées`,
    settleAllRead: 'Tout clore (lus)',
    showSettled: 'Afficher les clos',
    showMore: 'Afficher plus',
    loading: 'Chargement…',
    empty: 'Aucune discussion close',
    settledToast: 'Discussion close',
    settledWithWorkersToast: count =>
      count === 1 ? 'Discussion close + 1 sous-tâche' : `Discussion close + ${count} sous-tâches`,
    settledReadToast: count => (count === 1 ? '1 discussion lue close' : `${count} discussions lues closes`),
    willSettleWhenDone: 'Sera close à la fin',
    canceledSettleWhenDone: 'Clôture automatique annulée',
    unsettledToast: 'Remise dans les discussions actives',
    pendingAskBlocked: 'Répondez à la demande en attente avant de clore cette discussion.',
    settleFailed: 'Impossible de clore la discussion',
    unsettleFailed: 'Impossible de rouvrir la discussion',
    undo: 'Annuler',
    undoFailed: 'Impossible d’annuler',
    dropToSettle: 'Déposer pour clore',
    dropToUnsettle: 'Déposer pour rouvrir'
  },
  de: {
    settle: 'Abschließen',
    unsettle: 'Wieder öffnen',
    settled: 'Abgeschlossen',
    settledCount: count => `Abgeschlossen (${count})`,
    settleWhenDone: 'Bei Abschluss erledigen',
    cancelSettleWhenDone: 'Automatisches Abschließen abbrechen',
    settleWithWorkers: count =>
      count === 1 ? 'Abschließen + 1 fertiger Worker' : `Abschließen + ${count} fertige Worker`,
    settleAllRead: 'Alle gelesenen abschließen',
    showSettled: 'Abgeschlossene anzeigen',
    showMore: 'Mehr anzeigen',
    loading: 'Abgeschlossene werden geladen…',
    empty: 'Keine abgeschlossenen Chats',
    settledToast: 'Chat abgeschlossen',
    settledWithWorkersToast: count =>
      count === 1 ? 'Chat + 1 Worker abgeschlossen' : `Chat + ${count} Worker abgeschlossen`,
    settledReadToast: count =>
      count === 1 ? '1 gelesener Chat abgeschlossen' : `${count} gelesene Chats abgeschlossen`,
    willSettleWhenDone: 'Wird nach Fertigstellung abgeschlossen',
    canceledSettleWhenDone: 'Automatisches Abschließen abgebrochen',
    unsettledToast: 'Zurück in aktive Chats verschoben',
    pendingAskBlocked: 'Beantworte zuerst die offene Anfrage, bevor du diesen Chat abschließt.',
    settleFailed: 'Chat konnte nicht abgeschlossen werden',
    unsettleFailed: 'Chat konnte nicht wieder geöffnet werden',
    undo: 'Rückgängig',
    undoFailed: 'Konnte nicht rückgängig gemacht werden',
    dropToSettle: 'Zum Abschließen ablegen',
    dropToUnsettle: 'Zum Wiederöffnen ablegen'
  },
  es: {
    settle: 'Cerrar',
    unsettle: 'Reabrir',
    settled: 'Cerrados',
    settledCount: count => `Cerrados (${count})`,
    settleWhenDone: 'Cerrar al terminar',
    cancelSettleWhenDone: 'Cancelar cierre al terminar',
    settleWithWorkers: count =>
      count === 1 ? 'Cerrar + 1 tarea terminada' : `Cerrar + ${count} tareas terminadas`,
    settleAllRead: 'Cerrar todos los leídos',
    showSettled: 'Mostrar cerrados',
    showMore: 'Mostrar más',
    loading: 'Cargando cerrados…',
    empty: 'No hay chats cerrados',
    settledToast: 'Chat cerrado',
    settledWithWorkersToast: count =>
      count === 1 ? 'Chat cerrado + 1 tarea' : `Chat cerrado + ${count} tareas`,
    settledReadToast: count => (count === 1 ? '1 chat leído cerrado' : `${count} chats leídos cerrados`),
    willSettleWhenDone: 'Se cerrará al terminar',
    canceledSettleWhenDone: 'Cierre automático cancelado',
    unsettledToast: 'Devuelto a chats activos',
    pendingAskBlocked: 'Responde la solicitud pendiente antes de cerrar este chat.',
    settleFailed: 'No se pudo cerrar el chat',
    unsettleFailed: 'No se pudo reabrir el chat',
    undo: 'Deshacer',
    undoFailed: 'No se pudo deshacer',
    dropToSettle: 'Soltar para cerrar',
    dropToUnsettle: 'Soltar para reabrir'
  },
  ja: {
    settle: '完了にする',
    unsettle: 'アクティブに戻す',
    settled: '完了済み',
    settledCount: count => `完了済み (${count})`,
    settleWhenDone: '終了後に完了にする',
    cancelSettleWhenDone: '終了後の完了をキャンセル',
    settleWithWorkers: count => `完了にする + 終了済みワーカー ${count} 件`,
    settleAllRead: '既読をすべて完了にする',
    showSettled: '完了済みを表示',
    showMore: 'さらに表示',
    loading: '完了済みを読み込み中…',
    empty: '完了済みのチャットはありません',
    settledToast: 'チャットを完了にしました',
    settledWithWorkersToast: count => `チャットとワーカー ${count} 件を完了にしました`,
    settledReadToast: count => `既読チャット ${count} 件を完了にしました`,
    willSettleWhenDone: '終了後に自動で完了にします',
    canceledSettleWhenDone: '終了後の完了をキャンセルしました',
    unsettledToast: 'アクティブなチャットに戻しました',
    pendingAskBlocked: 'このチャットを完了にする前に、保留中のリクエストに回答してください。',
    settleFailed: 'チャットを完了にできませんでした',
    unsettleFailed: 'チャットを戻せませんでした',
    undo: '元に戻す',
    undoFailed: '元に戻せませんでした',
    dropToSettle: 'ドロップして完了にする',
    dropToUnsettle: 'ドロップして戻す'
  },
  zh: {
    settle: '归拢',
    unsettle: '恢复活跃',
    settled: '已归拢',
    settledCount: count => `已归拢 (${count})`,
    settleWhenDone: '完成后归拢',
    cancelSettleWhenDone: '取消完成后归拢',
    settleWithWorkers: count => `归拢 + ${count} 个已完成子任务`,
    settleAllRead: '归拢全部已读',
    showSettled: '显示已归拢',
    showMore: '显示更多',
    loading: '正在加载已归拢…',
    empty: '暂无已归拢聊天',
    settledToast: '已归拢聊天',
    settledWithWorkersToast: count => `已归拢聊天 + ${count} 个子任务`,
    settledReadToast: count => `已归拢 ${count} 个已读聊天`,
    willSettleWhenDone: '将在完成后自动归拢',
    canceledSettleWhenDone: '已取消完成后归拢',
    unsettledToast: '已恢复到活跃聊天',
    pendingAskBlocked: '请先回复待处理请求，再归拢此聊天。',
    settleFailed: '无法归拢聊天',
    unsettleFailed: '无法恢复聊天',
    undo: '撤销',
    undoFailed: '无法撤销',
    dropToSettle: '拖放以归拢',
    dropToUnsettle: '拖放以恢复'
  },
  zhHant: {
    settle: '收攏',
    unsettle: '恢復活躍',
    settled: '已收攏',
    settledCount: count => `已收攏 (${count})`,
    settleWhenDone: '完成後收攏',
    cancelSettleWhenDone: '取消完成後收攏',
    settleWithWorkers: count => `收攏 + ${count} 個已完成子任務`,
    settleAllRead: '收攏全部已讀',
    showSettled: '顯示已收攏',
    showMore: '顯示更多',
    loading: '正在載入已收攏…',
    empty: '尚無已收攏聊天',
    settledToast: '已收攏聊天',
    settledWithWorkersToast: count => `已收攏聊天 + ${count} 個子任務`,
    settledReadToast: count => `已收攏 ${count} 個已讀聊天`,
    willSettleWhenDone: '將在完成後自動收攏',
    canceledSettleWhenDone: '已取消完成後收攏',
    unsettledToast: '已恢復到活躍聊天',
    pendingAskBlocked: '請先回覆待處理請求，再收攏此聊天。',
    settleFailed: '無法收攏聊天',
    unsettleFailed: '無法恢復聊天',
    undo: '復原',
    undoFailed: '無法復原',
    dropToSettle: '拖放以收攏',
    dropToUnsettle: '拖放以恢復'
  },
  ar: {
    settle: 'إنهاء',
    unsettle: 'إعادة فتح',
    settled: 'منتهية',
    settledCount: count => `منتهية (${count})`,
    settleWhenDone: 'إنهاء عند الاكتمال',
    cancelSettleWhenDone: 'إلغاء الإنهاء عند الاكتمال',
    settleWithWorkers: count => (count === 1 ? 'إنهاء + مهمة فرعية مكتملة' : `إنهاء + ${count} مهام فرعية مكتملة`),
    settleAllRead: 'إنهاء جميع المقروءة',
    showSettled: 'إظهار المنتهية',
    showMore: 'إظهار المزيد',
    loading: 'جارٍ تحميل المنتهية…',
    empty: 'لا توجد محادثات منتهية',
    settledToast: 'تم إنهاء المحادثة',
    settledWithWorkersToast: count => (count === 1 ? 'تم إنهاء المحادثة + مهمة فرعية' : `تم إنهاء المحادثة + ${count} مهام فرعية`),
    settledReadToast: count => (count === 1 ? 'تم إنهاء محادثة مقروءة واحدة' : `تم إنهاء ${count} محادثات مقروءة`),
    willSettleWhenDone: 'سيتم الإنهاء عند الاكتمال',
    canceledSettleWhenDone: 'تم إلغاء الإنهاء عند الاكتمال',
    unsettledToast: 'تمت الإعادة إلى المحادثات النشطة',
    pendingAskBlocked: 'أجب عن الطلب المعلّق قبل إنهاء هذه المحادثة.',
    settleFailed: 'تعذّر إنهاء المحادثة',
    unsettleFailed: 'تعذّرت إعادة فتح المحادثة',
    undo: 'تراجع',
    undoFailed: 'تعذّر التراجع',
    dropToSettle: 'أفلت للإنهاء',
    dropToUnsettle: 'أفلت لإعادة الفتح'
  },
  ru: {
    settle: 'Завершить',
    unsettle: 'Вернуть в активные',
    settled: 'Завершённые',
    settledCount: count => `Завершённые (${count})`,
    settleWhenDone: 'Завершить по окончании',
    cancelSettleWhenDone: 'Отменить завершение по окончании',
    settleWithWorkers: count => `Завершить + ${count} заверш. задач`,
    settleAllRead: 'Завершить все прочитанные',
    showSettled: 'Показать завершённые',
    showMore: 'Показать ещё',
    loading: 'Загрузка завершённых…',
    empty: 'Нет завершённых чатов',
    settledToast: 'Чат завершён',
    settledWithWorkersToast: count => `Чат и ${count} задач завершены`,
    settledReadToast: count => `Завершено прочитанных чатов: ${count}`,
    willSettleWhenDone: 'Будет завершён по окончании',
    canceledSettleWhenDone: 'Автозавершение отменено',
    unsettledToast: 'Возвращён в активные чаты',
    pendingAskBlocked: 'Ответьте на ожидающий запрос перед завершением этого чата.',
    settleFailed: 'Не удалось завершить чат',
    unsettleFailed: 'Не удалось вернуть чат',
    undo: 'Отменить',
    undoFailed: 'Не удалось отменить',
    dropToSettle: 'Перетащите для завершения',
    dropToUnsettle: 'Перетащите, чтобы вернуть'
  }
}

export function settledCopy(t?: { settled?: SettledTranslations } | null): SettledTranslations {
  return t?.settled ?? settledTranslations.en
}
