window.OALots = {
  props: ["refreshKey"],
  data() { return { rows: [], err: "", loading: false, filter: "" }; },
  computed: {
    filtered() {
      const q = this.filter.trim().toLowerCase();
      if (!q) return this.rows;
      return this.rows.filter((r) => JSON.stringify(r).toLowerCase().includes(q));
    }
  },
  watch: { refreshKey() { this.load(); } },
  async mounted() { await this.load(); },
  methods: {
    async load() {
      this.loading = true;
      try { this.rows = await OAApi.lots(); this.err = ""; }
      catch (e) { this.err = e.message; }
      finally { this.loading = false; }
    },
    rowClass(row) {
      // 矿批亮 released 绿的前提是交割吨已过账；未过账先放显红，不放假绿
      if (row.status === "released" && row.settle_posted === false) return "row-bad";
      const s = row.status;
      if (s === "sealed" || s === "locked" || s === "posted" || s === "released") return "row-ok";
      if (s === "draft" || s === "open" || s === "running") return "row-warn";
      if (s === "rejected" || s === "voided") return "row-bad";
      return "";
    }
  },
  template: `
  <div class="view-lots">
    <div class="view-head">
      <h2 class="section-title">矿批台账</h2>
      <input class="filter-input" v-model="filter" placeholder="筛选关键字…" />
    </div>
    <div class="msg err" v-if="err">{{ err }}</div>
    <p class="hint" v-if="loading">加载中…</p>
    <div class="table-wrap" v-else>
      <table class="data-table">
        <thead><tr><th>code</th><th>mine_name</th><th>ore_kind</th><th>gross_tonnes</th><th>status</th><th>交割吨过账位</th></tr></thead>
        <tbody>
          <tr v-for="row in filtered" :key="row.id" :class="rowClass(row)">
            <td>{{ row.code }}</td><td>{{ row.mine_name }}</td><td>{{ row.ore_kind }}</td><td>{{ row.gross_tonnes }}</td>
            <td>{{ row.status }}</td>
            <td><span :class="['badge', row.settle_posted ? 'row-ok' : 'row-bad']">{{ row.settle_posted ? "posted" : "未过账" }}</span></td>
          </tr>
        </tbody>
      </table>
      <p class="foot" v-if="!filtered.length">暂无记录。</p>
      <p class="foot">共 {{ filtered.length }} 条 · 接口 /api/lots · 未过账先放的矿批标红</p>
    </div>
    <section class="panel help">
      <h3>业务提示</h3>
      <p>发运放行须交割吨已过账；未过账吨不得绑正式放行条。</p>
      <p>扣湿锁定后方可交割；交割回写并过账后方可发运放行。</p>
    </section>
  </div>`
};
