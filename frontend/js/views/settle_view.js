window.OASettle = {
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
      try { this.rows = await OAApi.settle(); this.err = ""; }
      catch (e) { this.err = e.message; }
      finally { this.loading = false; }
    },
    rowClass(row) {
      // 交割吨页：仅 posted（shippable=true）可绿；draft 等未过账吨一律不绿
      if (row.shippable === false) return "row-warn";
      const s = row.status;
      if (s === "sealed" || s === "locked" || s === "posted" || s === "released") return "row-ok";
      if (s === "draft" || s === "open" || s === "running") return "row-warn";
      if (s === "rejected" || s === "voided") return "row-bad";
      return "";
    }
  },
  template: `
  <div class="view-settle">
    <div class="view-head">
      <h2 class="section-title">交割吨台账</h2>
      <input class="filter-input" v-model="filter" placeholder="筛选关键字…" />
    </div>
    <div class="msg err" v-if="err">{{ err }}</div>
    <p class="hint" v-if="loading">加载中…</p>
    <div class="table-wrap" v-else>
      <table class="data-table">
        <thead><tr><th>code</th><th>lot_code</th><th>dry_tonnes</th><th>payable_cu_t</th><th>status</th><th>可放行位</th><th>已绑放行</th></tr></thead>
        <tbody>
          <tr v-for="row in filtered" :key="row.id" :class="rowClass(row)">
            <td>{{ row.code }}</td><td>{{ row.lot_code }}</td><td>{{ row.dry_tonnes }}</td><td>{{ row.payable_cu_t }}</td>
            <td>{{ row.status }}</td>
            <td><span :class="['badge', row.shippable ? 'row-ok' : 'row-bad']">{{ row.shippable ? "可放行" : "禁放行" }}</span></td>
            <td>{{ row.bound_ship_count }}</td>
          </tr>
        </tbody>
      </table>
      <p class="foot" v-if="!filtered.length">暂无记录。</p>
      <p class="foot">共 {{ filtered.length }} 条 · 接口 /api/settle · 未过账吨禁绑放行条</p>
    </div>
    <section class="panel help">
      <h3>业务提示</h3>
      <p>发运放行须交割吨已过账；未过账吨不得绑正式放行条，禁止先放后补。</p>
      <p>扣湿锁定后方可交割；交割回写并过账后方可发运放行。</p>
    </section>
  </div>`
};
