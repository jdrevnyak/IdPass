// Dashboard Logic

// Require authentication
requireAuth();

// Display user email
checkAuthState((user) => {
  if (user) {
    document.getElementById('userEmail').textContent = user.email;
  }
});

// School periods configuration
const PERIODS = [
  { name: 'Period 1', start: { h: 7, m: 25 }, end: { h: 8, m: 8 } },
  { name: 'Period 2', start: { h: 8, m: 12 }, end: { h: 8, m: 55 } },
  { name: 'Homeroom', start: { h: 8, m: 55 }, end: { h: 9, m: 1 } },
  { name: 'Period 3', start: { h: 9, m: 5 }, end: { h: 9, m: 48 } },
  { name: 'Period 4', start: { h: 9, m: 52 }, end: { h: 10, m: 35 } },
  { name: 'Period 5', start: { h: 10, m: 39 }, end: { h: 11, m: 22 } },
  { name: 'Period 6', start: { h: 11, m: 26 }, end: { h: 12, m: 9 } },
  { name: 'Period 7', start: { h: 12, m: 13 }, end: { h: 12, m: 56 } },
  { name: 'Period 8', start: { h: 13, m: 0 }, end: { h: 13, m: 43 } },
  { name: 'Period 9', start: { h: 13, m: 47 }, end: { h: 14, m: 30 } }
];

function getCurrentPeriod() {
  const now = new Date();
  const currentMinutes = now.getHours() * 60 + now.getMinutes();

  for (let i = 0; i < PERIODS.length; i++) {
    const period = PERIODS[i];
    const startMinutes = period.start.h * 60 + period.start.m;
    const endMinutes = period.end.h * 60 + period.end.m;

    if (currentMinutes >= startMinutes && currentMinutes < endMinutes) {
      return period.name;
    }

    // Check for passing period
    if (i < PERIODS.length - 1) {
      const nextPeriod = PERIODS[i + 1];
      const nextStartMinutes = nextPeriod.start.h * 60 + nextPeriod.start.m;
      if (currentMinutes >= endMinutes && currentMinutes < nextStartMinutes) {
        return 'Passing Period';
      }
    }
  }

  // Before school starts
  const firstPeriodStart = PERIODS[0].start.h * 60 + PERIODS[0].start.m;
  if (currentMinutes < firstPeriodStart) {
    return 'Before School';
  }

  // After school ends
  return 'After School';
}

// Update current period
function updateCurrentPeriod() {
  const period = getCurrentPeriod();
  document.getElementById('currentPeriod').textContent = period;
}

// Update period every minute
updateCurrentPeriod();
setInterval(updateCurrentPeriod, 60000);

// Get today's date in YYYY-MM-DD format (local timezone)
function getTodayDate() {
  const today = new Date();
  const year = today.getFullYear();
  const month = String(today.getMonth() + 1).padStart(2, '0');
  const day = String(today.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

// Format time for display
function formatTime(timestamp) {
  if (!timestamp) return '-';
  const date = new Date(timestamp);
  return date.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' });
}

// Calculate duration in minutes
function calculateDuration(start, end = null) {
  const startTime = new Date(start);
  const endTime = end ? new Date(end) : new Date();
  return Math.floor((endTime - startTime) / 1000 / 60);
}

// Track active breaks for end all functionality
let activeBreaksData = {
  bathroom: [],
  nurse: [],
  water: [],
  guidance: []
};

// Function to update button visibility
function updateEndAllButton() {
  const totalActive = activeBreaksData.bathroom.length + 
                      activeBreaksData.nurse.length + 
                      activeBreaksData.water.length +
                      activeBreaksData.guidance.length;
  const btn = document.getElementById('endAllBreaksBtn');
  if (btn) {
    btn.style.display = totalActive > 0 ? 'block' : 'none';
  }
}

// Function to end all active breaks
async function endAllActiveBreaks() {
  const totalActive = activeBreaksData.bathroom.length + 
                      activeBreaksData.nurse.length + 
                      activeBreaksData.water.length +
                      activeBreaksData.guidance.length;
  
  if (totalActive === 0) {
    alert('No active breaks to end');
    return;
  }

  const confirmMsg = `Are you sure you want to end all ${totalActive} active break(s) and visit(s)?\n\n` +
    `This will end:\n` +
    `- ${activeBreaksData.bathroom.length} bathroom break(s)\n` +
    `- ${activeBreaksData.nurse.length} nurse visit(s)\n` +
    `- ${activeBreaksData.water.length} water visit(s)\n` +
    `- ${activeBreaksData.guidance.length} guidance visit(s)`;
  
  if (!confirm(confirmMsg)) {
    return;
  }

  const btn = document.getElementById('endAllBreaksBtn');
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Ending...';
  }

  const endTime = new Date().toISOString();
  let successCount = 0;
  let errorCount = 0;
  const errors = [];

  try {
    // End bathroom breaks
    for (const doc of activeBreaksData.bathroom) {
      try {
        const data = doc.data();
        const startTime = new Date(data.break_start);
        const duration = Math.floor((new Date(endTime) - startTime) / 1000 / 60);
        
        await doc.ref.update({
          break_end: endTime,
          duration_minutes: duration
        });
        successCount++;
      } catch (error) {
        errorCount++;
        errors.push(`Bathroom break (${doc.id}): ${error.message}`);
      }
    }

    // End nurse visits
    for (const doc of activeBreaksData.nurse) {
      try {
        const data = doc.data();
        const startTime = new Date(data.visit_start);
        const duration = Math.floor((new Date(endTime) - startTime) / 1000 / 60);
        
        await doc.ref.update({
          visit_end: endTime,
          duration_minutes: duration
        });
        successCount++;
      } catch (error) {
        errorCount++;
        errors.push(`Nurse visit (${doc.id}): ${error.message}`);
      }
    }

    // End water visits
    for (const doc of activeBreaksData.water) {
      try {
        const data = doc.data();
        const startTime = new Date(data.visit_start);
        const duration = Math.floor((new Date(endTime) - startTime) / 1000 / 60);
        
        await doc.ref.update({
          visit_end: endTime,
          duration_minutes: duration
        });
        successCount++;
      } catch (error) {
        errorCount++;
        errors.push(`Water visit (${doc.id}): ${error.message}`);
      }
    }

    // End guidance visits
    for (const doc of activeBreaksData.guidance) {
      try {
        const data = doc.data();
        const startTime = new Date(data.visit_start);
        const duration = Math.floor((new Date(endTime) - startTime) / 1000 / 60);
        
        await doc.ref.update({
          visit_end: endTime,
          duration_minutes: duration
        });
        successCount++;
      } catch (error) {
        errorCount++;
        errors.push(`Guidance visit (${doc.id}): ${error.message}`);
      }
    }

    if (errorCount > 0) {
      alert(`Ended ${successCount} break(s)/visit(s) successfully.\n\n` +
            `Failed to end ${errorCount}:\n${errors.join('\n')}`);
    } else {
      alert(`Successfully ended all ${successCount} active break(s) and visit(s).`);
    }
  } catch (error) {
    console.error('Error ending all breaks:', error);
    alert(`Error ending breaks: ${error.message}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = 'End All Active Breaks';
    }
  }
}

// Attach click handler to button (script runs after DOM is loaded)
const endAllBreaksBtn = document.getElementById('endAllBreaksBtn');
if (endAllBreaksBtn) {
  endAllBreaksBtn.addEventListener('click', endAllActiveBreaks);
}

// Function to update students out display
function updateStudentsOutDisplay() {
  const studentsOut = [];
  
  // Add bathroom breaks
  activeBreaksData.bathroom.forEach((doc) => {
    const data = doc.data();
    studentsOut.push({
      name: data.student_name,
      type: 'Bathroom',
      start: data.break_start,
      duration: calculateDuration(data.break_start)
    });
  });
  
  // Add nurse visits
  activeBreaksData.nurse.forEach((doc) => {
    const data = doc.data();
    studentsOut.push({
      name: data.student_name,
      type: 'Nurse',
      start: data.visit_start,
      duration: calculateDuration(data.visit_start)
    });
  });
  
  // Add water visits
  activeBreaksData.water.forEach((doc) => {
    const data = doc.data();
    studentsOut.push({
      name: data.student_name,
      type: 'Water',
      start: data.visit_start,
      duration: calculateDuration(data.visit_start)
    });
  });

  // Add guidance visits
  activeBreaksData.guidance.forEach((doc) => {
    const data = doc.data();
    studentsOut.push({
      name: data.student_name,
      type: 'Guidance',
      start: data.visit_start,
      duration: calculateDuration(data.visit_start)
    });
  });

  // Update students out count
  document.getElementById('studentsOutCount').textContent = studentsOut.length;

  // Update students out list
  const listContainer = document.getElementById('studentsOutList');
  if (studentsOut.length === 0) {
    listContainer.innerHTML = '<div class="empty-state"><p>No students currently out</p></div>';
  } else {
    listContainer.innerHTML = studentsOut.map(student => `
      <div style="padding: 0.75rem; border-bottom: 1px solid var(--border-color);">
        <strong>${student.name}</strong> - ${student.type}<br>
        <small>Out for ${student.duration} minutes</small>
      </div>
    `).join('');
  }

  // Update button visibility
  updateEndAllButton();
}

// Listen for students currently on bathroom breaks
db.collection('bathroom_breaks')
  .where('break_end', '==', null)
  .onSnapshot((snapshot) => {
    activeBreaksData.bathroom = [];
    snapshot.forEach((doc) => {
      activeBreaksData.bathroom.push(doc);
    });
    updateStudentsOutDisplay();
  });

// Listen for nurse visits
db.collection('nurse_visits')
  .where('visit_end', '==', null)
  .onSnapshot((snapshot) => {
    activeBreaksData.nurse = [];
    snapshot.forEach((doc) => {
      activeBreaksData.nurse.push(doc);
    });
    updateStudentsOutDisplay();
  });

// Listen for water visits
db.collection('water_visits')
  .where('visit_end', '==', null)
  .onSnapshot((snapshot) => {
    activeBreaksData.water = [];
    snapshot.forEach((doc) => {
      activeBreaksData.water.push(doc);
    });
    updateStudentsOutDisplay();
  });

// Listen for guidance visits
db.collection('guidance_visits')
  .where('visit_end', '==', null)
  .onSnapshot((snapshot) => {
    activeBreaksData.guidance = [];
    snapshot.forEach((doc) => {
      activeBreaksData.guidance.push(doc);
    });
    updateStudentsOutDisplay();
  });

// Today's outing stats + recent activity — one date-bounded listener per
// collection. ISO start fields sort lexicographically, so a single-field
// range bills only today's documents (no composite index needed).
function getTomorrowDate() {
  const d = new Date();
  d.setDate(d.getDate() + 1);
  const year = d.getFullYear();
  const month = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

const today = getTodayDate();
const tomorrow = getTomorrowDate();
console.log('[DASHBOARD] Today\'s date:', today);

const todayOutings = {
  bathroom: [],
  nurse: [],
  water: [],
  guidance: []
};

function renderTodayStats() {
  const todayBreaks = todayOutings.bathroom;
  document.getElementById('totalBreaksToday').textContent = todayBreaks.length;
  const completedBreaks = todayBreaks.filter(b => b.duration_minutes && b.duration_minutes > 0);
  if (completedBreaks.length > 0) {
    const avgDuration = completedBreaks.reduce((sum, b) => sum + parseInt(b.duration_minutes), 0) / completedBreaks.length;
    document.getElementById('avgBreakDuration').textContent = Math.round(avgDuration);
  } else {
    document.getElementById('avgBreakDuration').textContent = '0';
  }

  document.getElementById('totalNurseVisits').textContent = todayOutings.nurse.length;
  document.getElementById('totalWaterVisits').textContent = todayOutings.water.length;
  document.getElementById('totalGuidanceVisits').textContent = todayOutings.guidance.length;
}

function renderRecentActivity() {
  const recentActivityBody = document.getElementById('recentActivityBody');
  const activities = [];

  todayOutings.bathroom.forEach((data) => {
    activities.push({
      name: data.student_name || 'Unknown',
      type: 'Bathroom',
      start: data.break_start,
      end: data.break_end,
      duration: data.duration_minutes,
      status: data.break_end ? 'Ended' : 'Active'
    });
  });
  todayOutings.nurse.forEach((data) => {
    activities.push({
      name: data.student_name || 'Unknown',
      type: 'Nurse',
      start: data.visit_start,
      end: data.visit_end,
      duration: data.duration_minutes,
      status: data.visit_end ? 'Ended' : 'Active'
    });
  });
  todayOutings.water.forEach((data) => {
    activities.push({
      name: data.student_name || 'Unknown',
      type: 'Water',
      start: data.visit_start,
      end: data.visit_end,
      duration: data.duration_minutes,
      status: data.visit_end ? 'Ended' : 'Active'
    });
  });
  todayOutings.guidance.forEach((data) => {
    activities.push({
      name: data.student_name || 'Unknown',
      type: 'Guidance',
      start: data.visit_start,
      end: data.visit_end,
      duration: data.duration_minutes,
      status: data.visit_end ? 'Ended' : 'Active'
    });
  });

  activities.sort((a, b) => new Date(b.start) - new Date(a.start));

  if (activities.length === 0) {
    recentActivityBody.innerHTML = '<tr><td colspan="6" class="empty-state">No activity today</td></tr>';
    return;
  }

  recentActivityBody.innerHTML = activities.slice(0, 10).map(activity => {
    const endTime = activity.end ? formatTime(activity.end) : '-';
    const duration = (activity.duration !== null && activity.duration !== undefined) ? activity.duration + ' min' : '-';
    const statusBadge = activity.status === 'Active' ? 'badge-active' : 'badge-ended';
    return `
      <tr>
        <td>${activity.name}</td>
        <td>${activity.type}</td>
        <td>${formatTime(activity.start)}</td>
        <td>${endTime}</td>
        <td>${duration}</td>
        <td><span class="badge ${statusBadge}">${activity.status}</span></td>
      </tr>
    `;
  }).join('');
}

function listenTodayOutings(collectionName, startField, key) {
  db.collection(collectionName)
    .where(startField, '>=', today)
    .where(startField, '<', tomorrow)
    .onSnapshot((snapshot) => {
      const rows = [];
      snapshot.forEach((doc) => {
        rows.push(doc.data());
      });
      todayOutings[key] = rows;
      renderTodayStats();
      renderRecentActivity();
    }, (error) => {
      console.error(`[DASHBOARD] Error listening to ${collectionName}:`, error);
    });
}

listenTodayOutings('bathroom_breaks', 'break_start', 'bathroom');
listenTodayOutings('nurse_visits', 'visit_start', 'nurse');
listenTodayOutings('water_visits', 'visit_start', 'water');
listenTodayOutings('guidance_visits', 'visit_start', 'guidance');

